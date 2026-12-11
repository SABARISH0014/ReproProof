fn main() {
    assert_eq!(itoa::Buffer::new().format(42), "42");
}

#[test]
fn formats_integer() {
    main();
}
