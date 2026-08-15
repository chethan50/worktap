"""The main Flask application for TempWork."""

from flask import Flask, render_template, request

from models import User, db

# Flask uses this object to find routes, templates, and application settings.
app = Flask(__name__)

# SQLite stores this project's data in a local tempwork.db file.
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///tempwork.db"

# Disable a feature we do not need; it avoids an unnecessary warning/overhead.
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Link the shared SQLAlchemy object from models.py with this Flask app.
db.init_app(app)

# Create the database tables if they do not already exist. An app context lets
# Flask-SQLAlchemy know which application's configuration it should use.
with app.app_context():
    db.create_all()


@app.route("/")
def home():
    """Provide a quick confirmation that the application is running."""
    return "TempWork is running!"


@app.route("/signup", methods=["GET", "POST"])
def signup():
    """Display the signup form or save a submitted new user."""
    if request.method == "GET":
        return render_template("signup.html")

    # Read and trim the values submitted by the HTML form.
    name = request.form.get("name", "").strip()
    phone = request.form.get("phone", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "")

    # Validate required fields and only accept the two roles supported by TempWork.
    if not name or not phone or not password or role not in {"owner", "worker"}:
        return "Please complete every field and select a valid role.", 400

    # Check first so people receive a clear message instead of a database error.
    if User.query.filter_by(phone=phone).first() is not None:
        return "That phone number is already registered. Please use another number.", 400

    # set_password hashes the password before the user is saved.
    user = User(name=name, phone=phone, role=role)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()

    return "Signup successful! Your TempWork account has been created."


if __name__ == "__main__":
    # debug=True restarts the development server after code changes and shows
    # helpful error pages. Do not use debug mode on a production server.
    app.run(debug=True)
