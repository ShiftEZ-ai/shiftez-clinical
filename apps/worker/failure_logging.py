"""Code metadata for worker failures."""
import os
from pathlib import Path
from traceback import walk_tb


def job_exception_fields(exc):
    # Walk code metadata without reading source lines or formatting the exception.
    root = Path(os.path.abspath(__file__)).parents[2]
    frames = []
    location = None
    for frame, line in walk_tb(exc.__traceback__):
        function = frame.f_code.co_name
        location = {"module": frame.f_globals.get("__name__"), "function": function, "line": line}
        path = Path(os.path.abspath(frame.f_code.co_filename))
        if path.is_relative_to(root):
            file = path.relative_to(root).as_posix()
            if file.startswith(("apps/", "packages/")):
                frames.append({"file": file, "line": line, "function": function})
    return {"exception_type": type(exc).__name__, "error_location": location, "error_frames": frames}
