class ChatNotFound(LookupError):
    """No such chat for this owner: the same answer if it never existed or is someone else's."""


class ChatBusy(Exception):
    """A reply to an earlier message is still being written."""
