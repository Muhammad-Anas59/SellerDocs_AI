from datetime import datetime
from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    knowledge_bases = db.relationship(
        "KnowledgeBase", backref="user", lazy=True, cascade="all, delete-orphan"
    )


class KnowledgeBase(db.Model):
    __tablename__ = "knowledge_bases"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    documents = db.relationship(
        "Document", backref="knowledge_base", lazy=True, cascade="all, delete-orphan"
    )
    messages = db.relationship(
        "Message", backref="knowledge_base", lazy=True, cascade="all, delete-orphan"
    )
    eval_cases = db.relationship(
        "EvalCase", backref="knowledge_base", lazy=True, cascade="all, delete-orphan"
    )

    @property
    def index_path(self):
        return f"faiss_indexes/kb_{self.id}.index"

    @property
    def meta_path(self):
        return f"faiss_indexes/kb_{self.id}.pkl"


class Document(db.Model):
    __tablename__ = "documents"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    knowledge_base_id = db.Column(
        db.Integer, db.ForeignKey("knowledge_bases.id"), nullable=False, index=True
    )
    filename = db.Column(db.String(255), nullable=False)
    filepath = db.Column(db.String(500), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)

    version = db.Column(db.Integer, default=1, nullable=False)
    is_current = db.Column(db.Boolean, default=True, nullable=False, index=True)
    replaces_document_id = db.Column(
        db.Integer, db.ForeignKey("documents.id"), nullable=True
    )

    replaces = db.relationship("Document", remote_side=[id])


class Message(db.Model):
    __tablename__ = "messages"

    id = db.Column(db.Integer, primary_key=True)
    knowledge_base_id = db.Column(
        db.Integer, db.ForeignKey("knowledge_bases.id"), nullable=False, index=True
    )
    role = db.Column(db.String(20), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class EvalCase(db.Model):
    """A single test question: what should be asked, and what a
    correct answer looks like."""
    __tablename__ = "eval_cases"

    id = db.Column(db.Integer, primary_key=True)
    knowledge_base_id = db.Column(
        db.Integer, db.ForeignKey("knowledge_bases.id"), nullable=False, index=True
    )
    question = db.Column(db.Text, nullable=False)
    expected_filename = db.Column(db.String(255), nullable=True)  # which doc should answer this
    expected_keywords = db.Column(db.Text, nullable=True)  # comma-separated facts to check for
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    results = db.relationship(
        "EvalResult", backref="eval_case", lazy=True, cascade="all, delete-orphan"
    )


class EvalResult(db.Model):
    """The outcome of running one EvalCase at a point in time — kept
    historically so you can see if retrieval quality changes over time."""
    __tablename__ = "eval_results"

    id = db.Column(db.Integer, primary_key=True)
    eval_case_id = db.Column(db.Integer, db.ForeignKey("eval_cases.id"), nullable=False, index=True)
    retrieved_filenames = db.Column(db.Text, nullable=False)  # comma-separated
    retrieval_hit = db.Column(db.Boolean, nullable=False)  # expected file was retrieved?
    answer_text = db.Column(db.Text, nullable=False)
    keywords_found = db.Column(db.Integer, default=0)
    keywords_total = db.Column(db.Integer, default=0)
    run_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)