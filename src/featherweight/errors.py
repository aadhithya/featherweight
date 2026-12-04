"""Errors of the library that an application meets by name: a run that cannot work as it is set up, and a request that cannot be taken."""


class SetupError(Exception):
    """The run is set up in a way that cannot work: no API key, an MCP server that cannot start, two tools with one
    name. The runner does not retry it."""


class BadRequest(ValueError):
    """A client's request is not valid. A web framework can answer it with a 4xx (422): the message says what is wrong."""


class AttachmentLimitError(BadRequest):
    """A conversation has more attachments, or more bytes of them, than the streaming agent allows (`max_attachments`,
    `max_bytes`). It is a `BadRequest`, so a handler for that answers it; a handler for this class can answer 413 (Payload
    Too Large) and leave 422 for the other bad requests. It is raised by `runner.stream()` before any run exists."""


class JobAlreadyExists(Exception):
    """`JobClient.trigger`: the job of this trigger exists, and there is nothing left to send for it (it was queued, or it was
    cancelled). Nothing was sent. `job_id` is that job's."""

    def __init__(self, job_id: str):
        super().__init__(job_id)  # the argument is the id, so that the exception can be copied and pickled
        self.job_id = job_id

    def __str__(self) -> str:
        return f"The job of this trigger already exists: {self.job_id}"


# 4xx codes that can succeed on a retry; every other 4xx means the request itself is wrong.
RETRYABLE_4XX = {408, 409, 429}
