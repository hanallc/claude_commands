"""Create the reply codes, saved hashes and notes that old versions made."""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass

from scripts.review_links import new_item_dialog, reply_proofs, reply_tokens, review_submissions

OLD_NONCE = "0123456789abcdef" * 2


@dataclass(frozen=True)
class OldReplyNote:
    """A note that holds the proof of its reply wait, as the first versions wrote it."""

    code: reply_tokens.RawReplyToken
    proof: reply_tokens.LegacyReplyProof
    clean: bytes


def old_code(saved: review_submissions.SavedSubmission) -> reply_tokens.RawReplyToken:
    """Give the code that an old command has for the current wait."""
    identity = saved.details.proof_identity(saved.id)
    seed = json.dumps((identity.number, identity.request_id, identity.revision)).encode()
    return reply_tokens.RawReplyToken("r" + base64.urlsafe_b64encode(hashlib.sha256(seed).digest()).decode()[:42])


def old_proof(saved: review_submissions.SavedSubmission) -> reply_tokens.LegacyReplyProof:
    return reply_tokens.LegacyReplyProof(reply_tokens.digest(old_code(saved)))


def save_old_proof(saved: review_submissions.SavedSubmission) -> reply_tokens.RawReplyToken:
    """Write the proof file of an old version for the current wait. Return the code."""
    write_old_proof(saved.details.proof_identity(saved.id), old_proof(saved))
    return old_code(saved)


def write_old_proof(identity: reply_proofs.SubmissionIdentity, proof: reply_tokens.LegacyReplyProof) -> None:
    path = reply_proofs.path_for(identity)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ = path.write_text(json.dumps({"sha256": proof.sha256, "nonce": OLD_NONCE}) + "\n")
    path.chmod(0o600)


def put_old_proof_in_note(saved: review_submissions.SavedSubmission, *, raw: bool = False) -> OldReplyNote:
    """Put the proof in the note. A raw note holds the code itself."""
    code, proof, clean = old_code(saved), old_proof(saved), saved.path.read_bytes()
    fields = {"reply_token": code} if raw else {"reply_token_sha256": proof.sha256, "reply_token_nonce": OLD_NONCE}
    marker, addition = '"images": []', ", " + json.dumps(fields)[1:-1]
    if saved.kind in (new_item_dialog.SubmissionKind.INVESTIGATION, new_item_dialog.SubmissionKind.BUG):
        # Investigations and Bugs store the submission as a JSON string.
        marker, addition = json.dumps(marker)[1:-1], json.dumps(addition)[1:-1]
    assert marker.encode() in clean
    _ = saved.path.write_bytes(clean.replace(marker.encode(), (marker + addition).encode(), 1))
    return OldReplyNote(code, proof, clean)
