//! Small arithmetic helpers.

/// Adds two numbers.
pub fn add(a: i64, b: i64) -> i64 {
    let total = a + b;
    return total;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn adds_two_numbers() {
        assert_eq!(add(2, 3), 5);
    }
}
