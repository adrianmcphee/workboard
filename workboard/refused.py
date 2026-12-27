"""The answer of a team board that says no."""


class Refused(ValueError):
    """The request breaks a rule of the board. The message says which."""
