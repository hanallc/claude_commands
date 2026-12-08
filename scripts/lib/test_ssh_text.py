import unittest

from scripts.lib import ssh_text


class SshTextTests(unittest.TestCase):
    def test_packed_text_is_one_short_line_that_unpacks_to_the_same_text(self) -> None:
        text = '{"rows": [' + ", ".join(['{"name": "unit", "machine": "natedev"}'] * 500) + "]}\n"
        packed = ssh_text.pack(text)
        self.assertNotIn("\n", packed)
        self.assertLess(len(packed), len(text) // 10)
        self.assertEqual(ssh_text.unpack(packed + "\n"), text)

    def test_unpack_refuses_text_that_pack_did_not_make(self) -> None:
        for other in ('{"rows": []}', "ssh: connection refused", "aGVsbG8="):
            with self.subTest(other=other), self.assertRaises(ValueError):
                _ = ssh_text.unpack(other)


if __name__ == "__main__":
    _ = unittest.main()
