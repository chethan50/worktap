"""Database models for the TempWork application."""

from datetime import datetime

from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

# Create one shared ORM object. app.py attaches it to the Flask application.
db = SQLAlchemy()


class User(db.Model):
    """A person using TempWork, either a business owner or a worker."""

    # A descriptive table name makes the database easier to inspect later.
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)

    # Phone numbers identify users at login, so each one must be unique.
    phone = db.Column(db.String(30), nullable=False, unique=True)

    # This stores a secure hash, never the original password text.
    password_hash = db.Column(db.String(256), nullable=False)

    # Application code validates that this is either "owner" or "worker".
    role = db.Column(db.String(20), nullable=False)

    # default=datetime.utcnow fills this in when a new User is created.
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def set_password(self, password):
        """Hash a password before it is written to the database."""
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        """Return True only when password matches this user's stored hash."""
        return check_password_hash(self.password_hash, password)
