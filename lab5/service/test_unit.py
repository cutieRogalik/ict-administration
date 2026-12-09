import unittest
from app import add


class TestAdd(unittest.TestCase):

    def test_positive_numbers(self):
        self.assertEqual(add(10, 20), 30)

    def test_negative_numbers(self):
        self.assertEqual(add(-5, -10), -15)

    def test_zero(self):
        self.assertEqual(add(0, 0), 0)

    def test_mixed_numbers(self):
        self.assertEqual(add(-5, 10), 5)


if __name__ == "__main__":
    unittest.main()
