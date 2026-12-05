from dataclasses import dataclass

from syscall_hids.data import format as fmt

@dataclass
class ParsedLine:
    timestamp: float  # absolute unix seconds
    syscall: str
    process_name: str
    direction: str
    arg_count: int
    tid: int | None = None


def parse_log_line(line: str) -> ParsedLine | None:
    """Parses one line of a .sc recording. Returns None for "garbage" lines."""
    fields = line.strip().split(" ")
    if len(fields) < fmt.MIN_RAW_FIELDS:
        return None

    try:
        timestamp_ns = int(fields[fmt.TIME_COLUMN_INDEX])
    except (ValueError, IndexError):
        return None

    try:
        syscall = fields[fmt.SYSCALL_COLUMN_INDEX]
        process_name = fields[fmt.PROCESS_NAME_COLUMN_INDEX]
        direction = fields[fmt.DIRECTION_COLUMN_INDEX]
    except IndexError:
        return None

    params_begin = fmt.PARAMS_BEGIN_INDEX
    tid: int | None = None
    if len(fields) > params_begin and fields[params_begin].startswith(fmt.TID_PREFIX):
        try:
            tid = int(fields[params_begin][len(fmt.TID_PREFIX):])
        except ValueError:
            return None
        params_begin += 1

    arg_count = max(0, len(fields) - params_begin)

    return ParsedLine(
        timestamp=timestamp_ns / 1e9,
        syscall=syscall,
        process_name=process_name,
        direction=direction,
        arg_count=arg_count,
        tid=tid,
    )


def read_recording(path: str) -> list[ParsedLine]:
    """Reads one .sc file and returns a list of parsed lines (without 'switch')."""
    lines: list[ParsedLine] = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            parsed = parse_log_line(raw_line)
            if parsed is not None and parsed.syscall != "switch":
                lines.append(parsed)
    return lines
