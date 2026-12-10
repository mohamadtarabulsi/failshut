"""Point-in-time guards: every read is bounded by an ``asof``, on both time axes.

A row has two instants: ``event_time`` (when the thing happened) and
``knowledge_time`` (when we could have known it, which restatements move later).
A read at ``asof`` may use a row only if ``event_time <= asof AND knowledge_time <= asof``.
Bounding only the first axis is the classic leak: a restated value, or one published
after the fact, reads as if it had been known all along.
"""
