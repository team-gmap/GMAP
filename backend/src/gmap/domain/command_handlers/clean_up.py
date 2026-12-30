"""Close a run whose agent stopped before it could do so itself: it crashed, ran out of time, or
could not reach the database at the very end.

Nobody says which step the agent stopped at, and it does not matter. What is stored answers the
two questions that count: was the answer saved, and does the run still hold the chat?
"""

from gmap.domain.model.run import Failure, Outcome
from gmap.domain.ports.chat_ports import ChatStore


def clean_up_run(user_id: str, space_id: str, run_id: str, chats: ChatStore) -> Outcome:
    """Safe to repeat. A run that already ended keeps its status, and a chat that another run
    holds by now is left alone: finish_run promises both. Raises LookupError if there is no such
    run."""
    run = chats.load_run(user_id, space_id, run_id)
    reply_seq = chats.find_reply(run)
    # Whether the chat was compacted, and what the answer cost, went away with the agent.
    if reply_seq is None:
        outcome = Outcome(status="failed", compacted=False, error=Failure.INTERNAL)
    else:
        outcome = Outcome(status="done", compacted=False, reply_seq=reply_seq)
    chats.finish_run(run, outcome)
    return outcome
