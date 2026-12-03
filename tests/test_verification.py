import base64
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from rag.database import connect, initialize_database
from rag.sessions import SessionStore
from rag.verification import validate_pair, save_verification, verification_summary, review_verification


def sample(color, size=(640, 480)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii")


class VerificationTests(unittest.TestCase):
    def test_pair_validation(self):
        card, face = validate_pair(sample("red"), sample("blue"))
        self.assertNotEqual(card, face)
        with self.assertRaises(ValueError):
            validate_pair(sample("red"), sample("red"))
        with self.assertRaises(ValueError):
            validate_pair(sample("red", (100, 100)), sample("blue"))
        with self.assertRaises(ValueError):
            validate_pair("data:image/jpeg;base64,broken!", sample("blue"))

    def test_session_link_and_private_review(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "db.sqlite3"
            initialize_database(path)
            with connect(path) as c:
                c.execute("""INSERT INTO "USER"(UserID,UserName,PasswordHash,Role,DisplayName,CreatedAt)
                             VALUES(1,'student','test','student','Student','2026-01-01')""")
            store = SessionStore(path)
            session = store.create("legacy-course", student_id=1)
            card, face = validate_pair(sample("red"), sample("blue"))
            with connect(path) as c:
                self.assertIsNone(verification_summary(c, session["id"]))
                with self.assertRaises(PermissionError):
                    save_verification(c, session["id"], 2, card, face)
                save_verification(c, session["id"], 1, card, face)
                self.assertEqual(verification_summary(c, session["id"])["status"], "pending")
                with self.assertRaises(PermissionError):
                    review_verification(c, session["id"], 2, "approved", "")
