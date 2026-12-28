use calc::add;

#[test]
fn adds_many_numbers() {
    assert_eq!((1..=10).fold(0, add), 55);
}
