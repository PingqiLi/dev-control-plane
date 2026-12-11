import unittest

from greetings import greeting


class GreetingTest(unittest.TestCase):
    def test_greets_the_named_person(self):
        self.assertEqual(greeting("Ari"), "Hello, Ari!")
