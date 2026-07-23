class ImporterError(Exception):
    """Expected operator-facing importer error."""


class InputError(ImporterError):
    """The source export is invalid, unsafe, incomplete, or unsupported."""


class ConversionError(ImporterError):
    """The source was parsed but could not be converted safely."""


class PushError(ImporterError):
    """A WrenLore API operation failed."""
