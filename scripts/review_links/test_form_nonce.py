"""Many forms share one read of random bytes, and each form has its own value."""
from __future__ import annotations

import secrets
import unittest
from typing import override
from unittest.mock import patch

from scripts.lib.fork_test_support import ForkChildren
from scripts.review_links import form_nonce, reply_tokens


class FormNonceTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        form_nonce._ready.clear()  # pyright: ignore[reportPrivateUsage]
        self.addCleanup(form_nonce._ready.clear)  # pyright: ignore[reportPrivateUsage]

    def test_many_forms_share_one_read_and_each_has_its_own_value(self) -> None:
        with patch.object(secrets, "token_hex", wraps=secrets.token_hex) as read:
            values = [form_nonce.take() for _ in range(form_nonce.NONCES_PER_READ)]
            self.assertEqual(read.call_count, 1)
            values.append(form_nonce.take())
            self.assertEqual(read.call_count, 2)
        self.assertEqual(len(set(values)), len(values))
        self.assertTrue(all(map(reply_tokens.valid_nonce, values)))

    def test_a_child_process_reads_its_own_values(self) -> None:
        _ = form_nonce.take()

        def show_value() -> int:
            print(form_nonce.take())
            return 0

        with ForkChildren() as children:
            value = children.start(show_value).result().stdout.strip()
        self.assertTrue(reply_tokens.valid_nonce(value))
        self.assertNotIn(value, form_nonce._ready)  # pyright: ignore[reportPrivateUsage]


if __name__ == "__main__":
    _ = unittest.main()
