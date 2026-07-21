import os
from flask import Flask, render_template, request, redirect, url_for, flash
from flask_login import (
    LoginManager, login_user, logout_user, login_required, current_user
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from config import Config
from models import db, User, KnowledgeBase, Document, Message, EvalCase, EvalResult
from utils import (
    extract_text, chunk_text, build_or_update_faiss_index,
    search_similar_chunks, generate_answer, remove_document_from_index,
    run_eval_case,
)
from flask_wtf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

app = Flask(__name__)
app.config.from_object(Config)


csrf = CSRFProtect(app)

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["200 per day", "50 per hour"],
    storage_uri="memory://",
)

db.init_app(app)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"

UPLOAD_DIR = "uploads"
ALLOWED_EXTENSIONS = {"pdf", "docx", "txt"}

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs("faiss_indexes", exist_ok=True)


@login_manager.user_loader

def load_user(user_id):
    return db.session.get(User, int(user_id))


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


# ---------- Auth ----------

@app.route("/signup", methods=["GET", "POST"])
@limiter.limit("5 per minute")
def signup():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        password = request.form["password"]
        if len(password) < 8:
            flash('Password must be at least 8 characters.')
            return redirect(url_for('signup'))

        if User.query.filter_by(email=email).first():
            flash("An account with that email already exists.", "error")
            return redirect(url_for("signup"))

        user = User(email=email, password_hash=generate_password_hash(password))
        db.session.add(user)
        db.session.commit()

        # Every new user starts with a default knowledge base
        default_kb = KnowledgeBase(user_id=user.id, name="My Documents")
        db.session.add(default_kb)
        db.session.commit()

        login_user(user)
        return redirect(url_for("index"))

    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def login():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        password = request.form["password"]

        user = User.query.filter_by(email=email).first()
        if user and check_password_hash(user.password_hash, password):
            login_user(user)
            return redirect(url_for("index"))

        flash("Invalid email or password.", "error")
        return redirect(url_for("login"))

    return render_template("login.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


# ---------- Home ----------

@app.route("/")
@login_required
def index():
    kbs = KnowledgeBase.query.filter_by(user_id=current_user.id).all()
    return render_template("index.html", knowledge_bases=kbs)


# ---------- Knowledge Bases ----------

@app.route("/knowledge-bases", methods=["GET", "POST"])
@login_required
def knowledge_bases():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("Give your knowledge base a name.", "error")
        else:
            kb = KnowledgeBase(user_id=current_user.id, name=name)
            db.session.add(kb)
            db.session.commit()
            flash(f"Created '{name}'.", "success")
        return redirect(url_for("knowledge_bases"))

    kbs = KnowledgeBase.query.filter_by(user_id=current_user.id).all()
    return render_template("knowledge_bases.html", knowledge_bases=kbs)


@app.route("/knowledge-bases/<int:kb_id>/rename", methods=["POST"])
@login_required
def rename_knowledge_base(kb_id):
    kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=current_user.id).first_or_404()
    new_name = request.form.get("name", "").strip()
    if new_name:
        kb.name = new_name
        db.session.commit()
    return redirect(url_for("knowledge_bases"))


@app.route("/knowledge-bases/<int:kb_id>/delete", methods=["POST"])
@login_required
def delete_knowledge_base(kb_id):
    kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=current_user.id).first_or_404()

    # Clean up FAISS files on disk
    for path in (kb.index_path, kb.meta_path):
        if os.path.exists(path):
            os.remove(path)

    db.session.delete(kb)
    db.session.commit()
    flash("Knowledge base deleted.", "success")
    return redirect(url_for("knowledge_bases"))


# ---------- Upload ----------

@app.route("/upload", methods=["GET", "POST"])
@login_required
@limiter.limit("20 per hour")
def upload():
    kb_id_for_replace_list = request.values.get("knowledge_base_id", type=int)
    kbs = KnowledgeBase.query.filter_by(user_id=current_user.id).all()

    replaceable_docs = []
    if kb_id_for_replace_list:
        replaceable_docs = Document.query.filter_by(
            knowledge_base_id=kb_id_for_replace_list, user_id=current_user.id, is_current=True
        ).all()

    if request.method == "POST":
        kb_id = request.form.get("knowledge_base_id", type=int)
        kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=current_user.id).first()

        if not kb:
            flash("Select a valid knowledge base.", "error")
            return redirect(url_for("upload"))

        file = request.files.get("file")
        if not file or file.filename == "":
            flash("Choose a file to upload.", "error")
            return redirect(url_for("upload", knowledge_base_id=kb_id))

        if not allowed_file(file.filename):
            flash("Only PDF, DOCX, and TXT files are supported.", "error")
            return redirect(url_for("upload", knowledge_base_id=kb_id))

        replace_id = request.form.get("replace_document_id", type=int)
        old_doc = None
        if replace_id:
            old_doc = Document.query.filter_by(
                id=replace_id, knowledge_base_id=kb.id, user_id=current_user.id
            ).first()

        filename = secure_filename(file.filename)
        filepath = os.path.join(UPLOAD_DIR, f"{current_user.id}_{kb.id}_{filename}")
        file.save(filepath)

        try:
            text = extract_text(filepath)
            chunks = chunk_text(text)
        except Exception as e:
            flash(f"Failed to process document: {e}", "error")
            return redirect(url_for("upload", knowledge_base_id=kb_id))

        new_doc = Document(
            user_id=current_user.id,
            knowledge_base_id=kb.id,
            filename=filename,
            filepath=filepath,
            version=(old_doc.version + 1) if old_doc else 1,
            replaces_document_id=old_doc.id if old_doc else None,
        )
        db.session.add(new_doc)
        db.session.flush()  # get new_doc.id before committing

        try:
            if old_doc:
                remove_document_from_index(kb, old_doc.id, old_doc.filename)
                old_doc.is_current = False

            build_or_update_faiss_index(
                kb, chunks, filename, app.config["GEMINI_API_KEY"], new_doc.id
            )
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to process document: {e}", "error")
            return redirect(url_for("upload", knowledge_base_id=kb_id))

        db.session.commit()

        if old_doc:
            flash(f"'{filename}' replaced '{old_doc.filename}' in '{kb.name}'.", "success")
        else:
            flash(f"'{filename}' uploaded to '{kb.name}'.", "success")

        return redirect(url_for("upload", knowledge_base_id=kb_id))

    return render_template(
        "upload.html",
        knowledge_bases=kbs,
        selected_kb_id=kb_id_for_replace_list,
        replaceable_docs=replaceable_docs,
    )


# ---------- Chat ----------

HISTORY_TURNS_TO_KEEP = 6  # last 6 messages (3 Q&A pairs) sent as context

@app.route("/chat", methods=["GET", "POST"])
@login_required
def chat():
    kbs = KnowledgeBase.query.filter_by(user_id=current_user.id).all()
    selected_kb_id = request.values.get("knowledge_base_id", type=int)

    if request.method == "POST":
        question = request.form.get("question", "").strip()
        kb = KnowledgeBase.query.filter_by(id=selected_kb_id, user_id=current_user.id).first()

        if not kb:
            flash("Select a knowledge base.", "error")
        elif not question:
            flash("Ask a question.", "error")
        else:
            history = (
                Message.query.filter_by(knowledge_base_id=kb.id)
                .order_by(Message.created_at.desc())
                .limit(HISTORY_TURNS_TO_KEEP)
                .all()
            )
            history.reverse()  # oldest first, for the prompt

            chunks = search_similar_chunks(kb, question, app.config["GEMINI_API_KEY"])
            if not chunks:
                answer = "No documents found in this knowledge base yet — upload one first."
            else:
                answer = generate_answer(
                    question, chunks, app.config["GEMINI_API_KEY"], history=history
                )

            db.session.add(Message(knowledge_base_id=kb.id, role="user", content=question))
            db.session.add(Message(knowledge_base_id=kb.id, role="assistant", content=answer))
            db.session.commit()

    thread = []
    if selected_kb_id:
        kb = KnowledgeBase.query.filter_by(id=selected_kb_id, user_id=current_user.id).first()
        if kb:
            thread = (
                Message.query.filter_by(knowledge_base_id=kb.id)
                .order_by(Message.created_at.asc())
                .all()
            )

    return render_template(
        "chat.html",
        knowledge_bases=kbs,
        selected_kb_id=selected_kb_id,
        thread=thread,
    )


@app.route("/chat/<int:kb_id>/clear", methods=["POST"])
@login_required
def clear_chat(kb_id):
    kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=current_user.id).first_or_404()
    Message.query.filter_by(knowledge_base_id=kb.id).delete()
    db.session.commit()
    flash("Conversation cleared.", "success")
    return redirect(url_for("chat", knowledge_base_id=kb.id))

@app.route("/evaluate", methods=["GET", "POST"])
@login_required
def evaluate():
    kbs = KnowledgeBase.query.filter_by(user_id=current_user.id).all()
    selected_kb_id = request.values.get("knowledge_base_id", type=int)

    if request.method == "POST":
        kb_id = request.form.get("knowledge_base_id", type=int)
        kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=current_user.id).first()

        if not kb:
            flash("Select a valid knowledge base.", "error")
            return redirect(url_for("evaluate"))

        question = request.form.get("question", "").strip()
        expected_filename = request.form.get("expected_filename", "").strip() or None
        expected_keywords = request.form.get("expected_keywords", "").strip() or None

        if not question:
            flash("Enter a test question.", "error")
        else:
            case = EvalCase(
                knowledge_base_id=kb.id,
                question=question,
                expected_filename=expected_filename,
                expected_keywords=expected_keywords,
            )
            db.session.add(case)
            db.session.commit()
            flash("Test case added.", "success")

        return redirect(url_for("evaluate", knowledge_base_id=kb_id))

    cases = []
    latest_results = {}
    if selected_kb_id:
        kb = KnowledgeBase.query.filter_by(id=selected_kb_id, user_id=current_user.id).first()
        if kb:
            cases = EvalCase.query.filter_by(knowledge_base_id=kb.id).all()
            for case in cases:
                result = (
                    EvalResult.query.filter_by(eval_case_id=case.id)
                    .order_by(EvalResult.run_at.desc())
                    .first()
                )
                if result:
                    latest_results[case.id] = result

    return render_template(
        "evaluate.html",
        knowledge_bases=kbs,
        selected_kb_id=selected_kb_id,
        cases=cases,
        latest_results=latest_results,
    )


@app.route("/evaluate/<int:kb_id>/run", methods=["POST"])
@login_required
def run_evaluation(kb_id):
    kb = KnowledgeBase.query.filter_by(id=kb_id, user_id=current_user.id).first_or_404()
    cases = EvalCase.query.filter_by(knowledge_base_id=kb.id).all()

    if not cases:
        flash("Add at least one test case first.", "error")
        return redirect(url_for("evaluate", knowledge_base_id=kb.id))

    for case in cases:
        outcome = run_eval_case(kb, case, app.config["GEMINI_API_KEY"])
        result = EvalResult(
            eval_case_id=case.id,
            retrieved_filenames=", ".join(outcome["retrieved_filenames"]),
            retrieval_hit=outcome["retrieval_hit"],
            answer_text=outcome["answer"],
            keywords_found=outcome["keywords_found"],
            keywords_total=outcome["keywords_total"],
        )
        db.session.add(result)

    db.session.commit()
    flash(f"Ran {len(cases)} test case(s).", "success")
    return redirect(url_for("evaluate", knowledge_base_id=kb.id))


@app.route("/evaluate/case/<int:case_id>/delete", methods=["POST"])
@login_required
def delete_eval_case(case_id):
    case = EvalCase.query.join(KnowledgeBase).filter(
        EvalCase.id == case_id, KnowledgeBase.user_id == current_user.id
    ).first_or_404()
    kb_id = case.knowledge_base_id
    db.session.delete(case)
    db.session.commit()
    return redirect(url_for("evaluate", knowledge_base_id=kb_id))

@app.route("/documents/<int:doc_id>/delete", methods=["POST"])
@login_required
def delete_document(doc_id):
    doc = Document.query.filter_by(id=doc_id, user_id=current_user.id).first_or_404()
    kb = KnowledgeBase.query.filter_by(id=doc.knowledge_base_id, user_id=current_user.id).first_or_404()

    remove_document_from_index(kb, doc.id, doc.filename)

    if os.path.exists(doc.filepath):
        os.remove(doc.filepath)

    db.session.delete(doc)
    db.session.commit()

    flash(f"'{doc.filename}' deleted from '{kb.name}'.", "success")
    return redirect(url_for("knowledge_bases"))

if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    debug_mode = os.environ.get("FLASK_ENV") != "production"
    app.run(debug=debug_mode)