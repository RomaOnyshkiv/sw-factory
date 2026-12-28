package sample;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

class CalcIT {

  @Test
  void addsManyNumbers() {
    int total = 0;
    for (int i = 1; i <= 10; i++) {
      total = Calc.add(total, i);
    }
    assertEquals(55, total);
  }
}
