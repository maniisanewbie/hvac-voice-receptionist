import logging

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(level: int | str = logging.INFO) -> None:
    """Configure application-wide logging.

    Never log API keys, credentials, authorization headers, raw audio, or
    sensitive conversation content.
    """
    logging.basicConfig(level=level, format=LOG_FORMAT)

