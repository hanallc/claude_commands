"""A line of a Rust file reads as the item that declares it, so a held finding can follow its declaration."""

from __future__ import annotations

from scripts.style import declarations
import unittest
from typing import final


from scripts.style.declarations import Declaration, DeclaredItem, ImplOrTraitItem, ModuleItem, read_declarations

@final
class DeclarationTests(unittest.TestCase):
    def test_an_item_in_an_inline_module_and_at_a_file_top_level_are_one_declaration(self) -> None:
        inline, = (item.declaration for item in read_declarations("mod a {\n    struct X;\n}\n").declared_items if item.declaration.name == "X")
        self.assertEqual(inline, read_declarations("struct X;\n").declared_items[0].declaration)


    def test_trait_membership_preserves_the_implementing_type_and_reads_qualified_generic_headers(self) -> None:
        headers = (
            ("impl Trait for Type", ("Trait",)),
            ("impl<T> crate::traits::Trait<T> for Type<T>", ("crate", "traits", "Trait")),
            ("impl<T> Trait for Type<T> where T: for<'a> Fn(&'a str)", ("Trait",)),
            ("impl<T: for<'a> Fn(&'a str)> Trait for Type<T>", ("Trait",)),
        )
        for header, path in headers:
            with self.subTest(header=header):
                source = header + " {\n    fn method(&self) {}\n}\n"
                item = next(item for item in read_declarations(source).declared_items if item.keyword_line == 2)
                self.assertIsInstance(item, DeclaredItem)
                with self.subTest(method=item.declaration.name):
                    self.assertEqual(item.declaration, Declaration("fn", "method", ImplOrTraitItem("Type")))
                    self.assertEqual(item.implemented_trait, declarations.ImplementedTrait(
                        path, ("<", "T", ">") if "Trait<T>" in header else ()))
                    self.assertEqual(declarations.declaration_line(item.declaration), "fn Type::method")

    def test_trait_arguments_distinguish_impls_and_ignore_only_whitespace(self) -> None:
        items = [read_declarations(header + " { fn method() {} }").declared_items[0].implemented_trait
                 for header in ("impl Trait<u8> for Type", "impl Trait<u16> for Type", "impl Trait < u8 > for Type")]
        self.assertNotEqual(items[0], items[1])
        self.assertEqual(items[0], items[2])

    def test_inherent_trait_body_and_nested_functions_do_not_inherit_trait_impl_membership(self) -> None:
        source = """impl Type {
    fn inherent() {}
}
trait Trait {
    fn required();
}
impl Trait for Type {
    fn method() {
        fn nested() {}
        { fn block_nested() {} }
    }
    const VALUE: u32 = {
        fn constant_nested() {}
        1
    };
}
"""
        items = {item.declaration.name: item for item in read_declarations(source).declared_items}
        self.assertEqual(items["inherent"].declaration.owner, ImplOrTraitItem("Type"))
        self.assertEqual(items["required"].declaration.owner, ImplOrTraitItem("Trait"))
        self.assertEqual(items["nested"].declaration.owner, ModuleItem())
        self.assertEqual([items[name].implemented_trait for name in ("inherent", "required", "nested", "block_nested", "constant_nested")],
                         [declarations.NoImplementedTrait()] * 5)
        self.assertEqual(items["method"].implemented_trait, declarations.ImplementedTrait(("Trait",)))

    def test_an_unreadable_trait_path_keeps_the_readable_impl_owner_without_claiming_membership(self) -> None:
        source = "impl <Type as Family>::Trait for Type {\n    fn method() {}\n}\n"
        item = next(item for item in read_declarations(source).declared_items if item.keyword_line == 2)
        self.assertIsInstance(item, DeclaredItem)
        with self.subTest(method=item.declaration.name):
            self.assertEqual(item.declaration, Declaration("fn", "method", ImplOrTraitItem("Type")))
            self.assertEqual(item.implemented_trait, declarations.UnreadableImplementedTrait())

    def test_implementing_type_metadata_keeps_the_complete_path_arguments_and_header_scope(self) -> None:
        source = """impl<T> Trait for one::Type<T> where T: Copy {
    fn first() {}
}
fn enclosing() {
    impl Trait for two::Type<u8> {
        fn second() {}
    }
}
impl Type {
    fn inherent() {}
}
"""
        file = read_declarations(source)
        items = {item.declaration.name: item for item in file.declared_items}
        first = items["first"].implemented_type
        second = items["second"].implemented_type
        self.assertIsInstance(first, declarations.ImplementedType)
        self.assertIsInstance(second, declarations.ImplementedType)
        if isinstance(first, declarations.ImplementedType) and isinstance(second, declarations.ImplementedType):
            self.assertEqual(first.path, ("one", "Type"))
            self.assertEqual(first.arguments, ("<", "T", ">"))
            self.assertEqual(first.position, declarations.FileLevelImpl())
            self.assertEqual(second.path, ("two", "Type"))
            self.assertEqual(second.arguments, ("<", "u8", ">"))
            self.assertIsInstance(second.position, declarations.BlockScopedImpl)
        self.assertEqual(items["first"].declaration.owner, items["second"].declaration.owner)
        self.assertEqual(items["inherent"].implemented_type, declarations.ImplementedType(("Type",)))
        self.assertEqual(items["enclosing"].implemented_type, declarations.NoImplementedType())
