package sample;

/** Small arithmetic helpers. */
public final class Calc {

  private Calc() {}

  /**
   * Adds two numbers.
   *
   * @param a the first number
   * @param b the second number
   * @return the sum of {@code a} and {@code b}
   */
  public static int add(int a, int b) {
    return a + b;
  }

  /**
   * Length of a text, or of nothing.
   *
   * @param text the text
   * @return its length
   */
  public static int length(String text) {
    String missing = null;
    if (text.isEmpty()) {
      return missing.length();
    }
    return text.length();
  }
}
