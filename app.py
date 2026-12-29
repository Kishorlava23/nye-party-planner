import csv
import io
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from urllib.parse import quote

from flask import (
    Flask, render_template, request, redirect, url_for, flash,
    session, send_file, abort, make_response
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.pool import NullPool
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash
from PIL import Image, ImageOps
from reportlab.lib.pagesizes import A5
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
import qrcode
from supabase import create_client


db = SQLAlchemy()
csrf = CSRFProtect()

ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def utcnow():
    return datetime.now(timezone.utc)


class Participant(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    registration_id = db.Column(db.String(24), unique=True, nullable=False, index=True)
    pass_token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    mobile = db.Column(db.String(10), nullable=False)
    guests = db.Column(db.Integer, nullable=False, default=1)
    contribution = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    drink_preference = db.Column(db.String(80), nullable=False)
    special_requests = db.Column(db.Text, nullable=True)
    payment_status = db.Column(db.String(20), nullable=False, default="Pending")
    # Stores a private Supabase Storage object path, not a local filename.
    photo_filename = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(40), nullable=False)
    description = db.Column(db.String(180), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


def make_registration_id():
    return "NYE-" + uuid.uuid4().hex[:10].upper()


def storage_upload(app, object_path, file_bytes, content_type):
    """Upload bytes to the configured private Supabase Storage bucket."""
    client = app.extensions.get("supabase")
    if client is None:
        raise RuntimeError(
            "Supabase Storage is not configured. Set SUPABASE_URL and "
            "SUPABASE_SECRET_KEY in the hosting environment."
        )

    bucket = app.config["SUPABASE_BUCKET"]
    client.storage.from_(bucket).upload(
        path=object_path,
        file=file_bytes,
        file_options={
            "content-type": content_type,
            "upsert": "true",
        },
    )


def storage_download(app, object_path):
    """Download an object from the private bucket using the server-side key."""
    client = app.extensions.get("supabase")
    if client is None:
        raise RuntimeError("Supabase Storage is not configured.")

    return client.storage.from_(app.config["SUPABASE_BUCKET"]).download(object_path)


def storage_remove(app, object_path):
    """Best-effort removal of an old object after its replacement is saved."""
    client = app.extensions.get("supabase")
    if client is None or not object_path:
        return
    try:
        client.storage.from_(app.config["SUPABASE_BUCKET"]).remove([object_path])
    except Exception:
        app.logger.exception("Could not remove old Supabase Storage object: %s", object_path)


def pass_object_path(participant):
    return f"passes/{participant.registration_id}.pdf"


def generate_pass_pdf(app, participant):
    """Generate a PDF in memory and save it to private Supabase Storage."""
    verify_url = (
        f"{app.config['PUBLIC_BASE_URL'].rstrip('/')}"
        f"/verify/{participant.pass_token}"
    )

    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(verify_url)
    qr.make(fit=True)
    qr_buffer = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(qr_buffer, format="PNG")
    qr_buffer.seek(0)

    page_w, page_h = A5
    pdf_buffer = io.BytesIO()
    c = canvas.Canvas(pdf_buffer, pagesize=A5)

    c.setFillColor(colors.HexColor("#10101a"))
    c.rect(0, 0, page_w, page_h, fill=1, stroke=0)

    c.setFillColor(colors.HexColor("#e8c477"))
    c.setFont("Helvetica-Bold", 13)
    c.drawCentredString(page_w / 2, page_h - 22 * mm, "NYE 2027")
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 22)
    c.drawCentredString(page_w / 2, page_h - 36 * mm, "THE LAST NIGHT")
    c.drawCentredString(page_w / 2, page_h - 46 * mm, "OF 2026")

    c.setFillColor(colors.HexColor("#e8c477"))
    c.setFont("Helvetica", 9)
    c.drawCentredString(page_w / 2, page_h - 58 * mm, "31 DECEMBER 2026")

    photo_drawn = False
    if participant.photo_filename:
        try:
            photo_bytes = storage_download(app, participant.photo_filename)
            photo_image = ImageReader(io.BytesIO(photo_bytes))
            c.drawImage(
                photo_image,
                page_w / 2 - 16 * mm,
                page_h - 101 * mm,
                width=32 * mm,
                height=32 * mm,
                preserveAspectRatio=True,
                mask="auto",
                anchor="c",
            )
            photo_drawn = True
        except Exception:
            app.logger.exception(
                "Could not load participant photo for pass %s",
                participant.registration_id,
            )

    if not photo_drawn:
        c.setFillColor(colors.HexColor("#292938"))
        c.circle(page_w / 2, page_h - 85 * mm, 16 * mm, fill=1, stroke=0)
        initials = "".join(part[0] for part in participant.name.split()[:2]).upper()
        c.setFillColor(colors.HexColor("#e8c477"))
        c.setFont("Helvetica-Bold", 16)
        c.drawCentredString(page_w / 2, page_h - 87 * mm, initials or "G")

    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 17)
    c.drawCentredString(page_w / 2, page_h - 112 * mm, participant.name)
    c.setFillColor(colors.HexColor("#e8c477"))
    c.setFont("Helvetica", 9)
    c.drawCentredString(page_w / 2, page_h - 121 * mm, participant.registration_id)

    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString(page_w / 2, 42 * mm, "SRI RK TRADERS · ROOM NO. 103")
    c.setFont("Helvetica", 8)
    c.drawCentredString(page_w / 2, 35 * mm, "Scan at entry to verify this pass")
    c.drawImage(
        ImageReader(qr_buffer),
        page_w / 2 - 17 * mm,
        7 * mm,
        width=34 * mm,
        height=25 * mm,
        preserveAspectRatio=True,
        mask="auto",
    )
    c.save()

    pdf_buffer.seek(0)
    storage_upload(
        app,
        pass_object_path(participant),
        pdf_buffer.getvalue(),
        "application/pdf",
    )
    return pass_object_path(participant)


def get_or_create_pass(app, participant):
    """Return the PDF bytes, recreating the object if it is missing."""
    object_path = pass_object_path(participant)
    try:
        return storage_download(app, object_path)
    except Exception:
        app.logger.info(
            "Pass not found in Storage; regenerating %s",
            participant.registration_id,
        )
        generate_pass_pdf(app, participant)
        return storage_download(app, object_path)


def create_app():
    app = Flask(__name__)

    database_url = os.environ.get("DATABASE_URL", "sqlite:///nye_party.db")
    if database_url.startswith("postgres://"):
        database_url = database_url.replace(
            "postgres://", "postgresql+psycopg://", 1
        )
    elif database_url.startswith("postgresql://"):
        database_url = database_url.replace(
            "postgresql://", "postgresql+psycopg://", 1
        )

    # Vercel runs this Flask app in serverless functions. NullPool avoids
    # keeping process-local database connections open between invocations.
    engine_options = {}
    if database_url.startswith("postgresql+psycopg://"):
        engine_options = {
            "poolclass": NullPool,
            "connect_args": {
                # Transaction Pooler is not compatible with persistent
                # prepared statements; disable psycopg auto-prepare.
                "prepare_threshold": None,
                "sslmode": "require",
            },
        }

    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-this-secret"),
        SQLALCHEMY_DATABASE_URI=database_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS=engine_options,
        PUBLIC_BASE_URL=os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:5000"),
        SUPABASE_BUCKET=os.environ.get("SUPABASE_BUCKET", "nye-2027-passes"),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    )

    supabase_url = os.environ.get("SUPABASE_URL")
    supabase_secret_key = os.environ.get("SUPABASE_SECRET_KEY")
    if supabase_url and supabase_secret_key:
        app.extensions["supabase"] = create_client(
            supabase_url, supabase_secret_key
        )
    else:
        app.extensions["supabase"] = None

    db.init_app(app)
    csrf.init_app(app)

    @app.before_request
    def initialize_database():
        if not getattr(app, "_db_initialized", False):
            with app.app_context():
                db.create_all()
                admin_user = os.environ.get("ADMIN_USERNAME")
                admin_password = os.environ.get("ADMIN_PASSWORD")
                if admin_user and admin_password:
                    app.config["ADMIN_USERNAME"] = admin_user
                    app.config["ADMIN_PASSWORD_HASH"] = generate_password_hash(
                        admin_password
                    )
                app._db_initialized = True

    def admin_required(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not session.get("is_admin"):
                return redirect(url_for("admin_login", next=request.path))
            return fn(*args, **kwargs)
        return wrapped

    @app.route("/")
    def home():
        return render_template("index.html")

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            mobile = request.form.get("mobile", "").strip()
            drink = request.form.get("drink_preference", "").strip()
            special = request.form.get("special_requests", "").strip()

            try:
                guests = int(request.form.get("guests", "1"))
                contribution = Decimal(request.form.get("contribution", "0"))
            except (ValueError, InvalidOperation):
                flash("Please enter valid guest and contribution amounts.", "error")
                return render_template("register.html"), 400

            allowed_drinks = {
                "Beer", "Whisky", "Vodka", "Rum", "Wine",
                "Soft Drinks / Mocktails", "Other",
            }
            if not name or len(name) > 120 or not mobile.isdigit() or len(mobile) != 10:
                flash(
                    "Enter your name and a valid 10-digit Indian mobile number.",
                    "error",
                )
                return render_template("register.html"), 400
            if (
                guests < 1
                or guests > 20
                or contribution < 0
                or contribution > Decimal("1000000")
            ):
                flash("Check the guest count and contribution amount.", "error")
                return render_template("register.html"), 400
            if drink not in allowed_drinks:
                flash("Please select a drink preference.", "error")
                return render_template("register.html"), 400

            participant = Participant(
                registration_id=make_registration_id(),
                pass_token=uuid.uuid4().hex + uuid.uuid4().hex,
                name=name,
                mobile=mobile,
                guests=guests,
                contribution=contribution.quantize(Decimal("0.01")),
                drink_preference=drink,
                special_requests=special,
            )
            db.session.add(participant)
            db.session.commit()

            try:
                generate_pass_pdf(app, participant)
            except Exception:
                app.logger.exception(
                    "Could not create digital pass for %s",
                    participant.registration_id,
                )
                flash(
                    "Your registration was saved, but pass generation failed. "
                    "Please contact the event admin.",
                    "error",
                )
                return redirect(url_for("pass_view", token=participant.pass_token))

            return redirect(url_for("pass_view", token=participant.pass_token))

        return render_template("register.html")

    @app.route("/pass/<token>")
    def pass_view(token):
        participant = Participant.query.filter_by(
            pass_token=token
        ).first_or_404()
        try:
            get_or_create_pass(app, participant)
        except Exception:
            app.logger.exception(
                "Could not ensure PDF pass exists for %s",
                participant.registration_id,
            )
            flash(
                "Your registration is saved, but the PDF pass is temporarily "
                "unavailable. Please contact the event admin.",
                "error",
            )

        whatsapp_text = (
            f"Hi {participant.name}! Your NYE 2027 digital pass is ready: "
            f"{url_for('pass_view', token=participant.pass_token, _external=True)}"
        )
        whatsapp_url = "https://wa.me/?text=" + quote(whatsapp_text)
        return render_template(
            "pass.html",
            participant=participant,
            whatsapp_url=whatsapp_url,
        )

    @app.route("/pass/<token>/download")
    def pass_download(token):
        participant = Participant.query.filter_by(
            pass_token=token
        ).first_or_404()
        try:
            pdf_bytes = get_or_create_pass(app, participant)
        except Exception:
            app.logger.exception(
                "Could not retrieve pass for %s",
                participant.registration_id,
            )
            abort(503, description="The digital pass is temporarily unavailable.")

        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{participant.registration_id}-NYE-pass.pdf",
        )

    @app.route("/verify/<token>")
    def verify_pass(token):
        participant = Participant.query.filter_by(
            pass_token=token
        ).first_or_404()
        return render_template("verify.html", participant=participant)

    @app.route("/admin/login", methods=["GET", "POST"])
    def admin_login():
        if request.method == "POST":
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            expected_user = app.config.get("ADMIN_USERNAME")
            password_hash = app.config.get("ADMIN_PASSWORD_HASH")

            if (
                expected_user
                and password_hash
                and username == expected_user
                and check_password_hash(password_hash, password)
            ):
                session.clear()
                session["is_admin"] = True
                session["admin_user"] = username
                return redirect(url_for("admin_dashboard"))

            flash(
                "Invalid admin credentials. Check your hosting environment variables.",
                "error",
            )
        return render_template("admin_login.html")

    @app.route("/admin/logout", methods=["POST"])
    @admin_required
    def admin_logout():
        session.clear()
        flash("You have been logged out.", "success")
        return redirect(url_for("home"))

    @app.route("/admin")
    @admin_required
    def admin_dashboard():
        participants = Participant.query.order_by(
            Participant.created_at.desc()
        ).all()
        expenses = Expense.query.order_by(Expense.created_at.desc()).all()
        total_contributions = (
            db.session.query(
                db.func.coalesce(db.func.sum(Participant.contribution), 0)
            )
            .filter_by(payment_status="Paid")
            .scalar()
        )
        total_expenses = db.session.query(
            db.func.coalesce(db.func.sum(Expense.amount), 0)
        ).scalar()
        pending_total = (
            db.session.query(
                db.func.coalesce(db.func.sum(Participant.contribution), 0)
            )
            .filter_by(payment_status="Pending")
            .scalar()
        )
        return render_template(
            "admin.html",
            participants=participants,
            expenses=expenses,
            total_contributions=total_contributions,
            total_expenses=total_expenses,
            pending_total=pending_total,
            balance=Decimal(str(total_contributions))
            - Decimal(str(total_expenses)),
        )

    @app.route(
        "/admin/participant/<int:participant_id>/payment",
        methods=["POST"],
    )
    @admin_required
    def update_payment(participant_id):
        participant = Participant.query.get_or_404(participant_id)
        status = request.form.get("payment_status")
        if status not in {"Pending", "Paid", "Waived"}:
            abort(400)

        participant.payment_status = status
        db.session.commit()
        flash(f"Payment status updated for {participant.name}.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route(
        "/admin/participant/<int:participant_id>/photo",
        methods=["POST"],
    )
    @admin_required
    def upload_photo(participant_id):
        participant = Participant.query.get_or_404(participant_id)
        upload = request.files.get("photo")

        if not upload or not upload.filename:
            flash("Choose an image first.", "error")
            return redirect(url_for("admin_dashboard"))

        filename = upload.filename
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            flash("Upload a JPG, PNG or WEBP image.", "error")
            return redirect(url_for("admin_dashboard"))

        try:
            image = Image.open(upload.stream)
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((1200, 1200))

            image_buffer = io.BytesIO()
            image.save(
                image_buffer,
                format="JPEG",
                quality=88,
                optimize=True,
            )
            image_bytes = image_buffer.getvalue()
        except Exception:
            flash(
                "That image could not be processed. Please try another file.",
                "error",
            )
            return redirect(url_for("admin_dashboard"))

        new_object_path = f"participants/{uuid.uuid4().hex}.jpg"
        old_object_path = participant.photo_filename

        try:
            storage_upload(
                app,
                new_object_path,
                image_bytes,
                "image/jpeg",
            )
        except Exception:
            app.logger.exception(
                "Photo upload failed for participant %s", participant.id
            )
            flash(
                "Photo upload failed. Please check the Supabase Storage "
                "configuration and try again.",
                "error",
            )
            return redirect(url_for("admin_dashboard"))

        try:
            participant.photo_filename = new_object_path
            db.session.commit()
            generate_pass_pdf(app, participant)
        except Exception:
            db.session.rollback()
            # Restore the previous photo reference if pass regeneration fails.
            participant = Participant.query.get(participant_id)
            if participant is not None:
                participant.photo_filename = old_object_path
                db.session.commit()
            storage_remove(app, new_object_path)
            app.logger.exception(
                "Pass regeneration failed for participant %s", participant_id
            )
            flash(
                "The photo was uploaded, but pass regeneration failed. "
                "The previous photo has been retained. Please try again.",
                "error",
            )
            return redirect(url_for("admin_dashboard"))

        if old_object_path:
            storage_remove(app, old_object_path)

        flash(
            f"Photo updated and pass regenerated for {participant.name}.",
            "success",
        )
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/expenses", methods=["POST"])
    @admin_required
    def add_expense():
        category = request.form.get("category", "")
        description = request.form.get("description", "").strip()

        try:
            amount = Decimal(request.form.get("amount", "0"))
        except InvalidOperation:
            amount = Decimal("-1")

        if (
            category not in {"Food", "Drinks", "Decorations", "Other"}
            or not description
            or amount <= 0
        ):
            flash(
                "Enter a valid expense category, description and amount.",
                "error",
            )
            return redirect(url_for("admin_dashboard"))

        db.session.add(
            Expense(
                category=category,
                description=description,
                amount=amount.quantize(Decimal("0.01")),
            )
        )
        db.session.commit()
        flash("Expense added.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/export.csv")
    @admin_required
    def export_csv():
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Registration ID", "Name", "Mobile", "Guests", "Contribution",
                "Drink preference", "Payment status", "Special requests", "Created",
            ]
        )

        for participant in Participant.query.order_by(
            Participant.created_at.desc()
        ).all():
            writer.writerow(
                [
                    participant.registration_id,
                    participant.name,
                    participant.mobile,
                    participant.guests,
                    participant.contribution,
                    participant.drink_preference,
                    participant.payment_status,
                    participant.special_requests or "",
                    participant.created_at,
                ]
            )

        response = make_response("\ufeff" + output.getvalue())
        response.headers["Content-Type"] = "text/csv; charset=utf-8"
        response.headers["Content-Disposition"] = (
            "attachment; filename=nye-registrations.csv"
        )
        return response

    @app.errorhandler(413)
    def too_large(_error):
        flash("Image is too large. Maximum upload size is 5 MB.", "error")
        return redirect(url_for("admin_dashboard"))

    return app


app = create_app()


if __name__ == "__main__":
    app.run(debug=True)
