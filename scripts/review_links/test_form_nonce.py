"""Many forms share one read of random bytes, and each form has its own value."""
from __future__ import annotations

import re
import secrets
import unittest
from typing import override
from unittest.mock import patch

from scripts.lib.fork_test_support import ForkChildren
from scripts.review_links import form_nonce, list_page

NONCE = re.compile(r"\A[0-9a-f]{32}\Z")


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
        for value in values:
            self.assertRegex(value, NONCE)

    def test_a_child_process_reads_its_own_values(self) -> None:
        _ = form_nonce.take()

        def show_value() -> int:
            print(form_nonce.take())
            return 0

        with ForkChildren() as children:
            value = children.start(show_value).result().stdout.strip()
        self.assertRegex(value, NONCE)
        self.assertNotIn(value, form_nonce._ready)  # pyright: ignore[reportPrivateUsage]

    def test_each_copy_of_a_page_gets_its_own_values_and_signatures(self) -> None:
        with form_nonce.recording() as forms:
            state = "a" * 64
            request = form_nonce.take() + state + "~owner"
            token = list_page.signed_token("secret", "keeper", "L1", request)
            fixed = list_page.signed_token("secret", "keeper", "L1", "go:A1")
            body = f'<input value="{request}"><input value="{token}"><input value="{fixed}">'.encode()
        copies = [body, forms.renew(body), forms.renew(body)]
        requests: set[str] = set()
        for copy in copies:
            shown, signature, go = copy.decode().split('"')[1::2]
            self.assertTrue(shown.endswith(state + "~owner"))
            self.assertEqual(signature, list_page.signed_token("secret", "keeper", "L1", shown))
            self.assertEqual(go, fixed)
            requests.add(shown)
        self.assertEqual(len(requests), len(copies))
        self.assertEqual(forms.without_values(body).decode(),
                         f'<input value="{state}~owner"><input value=""><input value="{fixed}">')


if __name__ == "__main__":
    _ = unittest.main()
