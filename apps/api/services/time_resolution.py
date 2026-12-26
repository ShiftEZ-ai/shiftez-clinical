"""Resolve a save's local wall times in the department timezone together."""
from datetime import date

from apps.api.errors import Problem, require
from packages.domain.time import LOCAL_TIME_UNRESOLVED, LocalTimeChoiceMismatch, LocalTimeUnresolved, day_words, local_midnight, local_stamp


def resolve(local, zone, choice=None, *, include_unresolved=False, whole_day=False):
    require(len(local) == 16 and local[10] == 'T', 'LOCAL_TIME_INVALID',
            'Use a complete local date and minute')
    require(not whole_day or local[11:] == '00:00' and choice is None, 'LOCAL_TIME_INVALID',
            'A whole day starts at 00:00 and takes no choice of time')
    try:
        if whole_day:
            return {'instant': local_midnight(date.fromisoformat(local[:10]), zone).isoformat()}
        try:
            return {'instant': local_stamp(date.fromisoformat(local[:10]), local[11:], zone, choice).isoformat()}
        except LocalTimeChoiceMismatch as error:
            raise Problem(422, 'VALUE_INVALID', str(error),
                          error.unresolved.details() if error.unresolved else None) from error
        except LocalTimeUnresolved as error:
            details = error.details()
            if include_unresolved:
                return {'unresolved': details}
            raise Problem(422, 'VALUE_INVALID', error.words(), details) from error
    except OverflowError:
        raise ValueError('Dated instants must be representable in UTC') from None


def require_series_times(issues, invalid_duration_dates, reasons):
    """`reasons`: the sentence of each refused date, as the preview shows it (series_conflicts.duration_reasons)."""
    invalid = {'invalid_duration_dates': invalid_duration_dates, **({'invalid_duration_reasons': reasons} if reasons else {})}
    require(not issues, 'SERIES_TIME_UNRESOLVED',
            f'Cannot expand recurring template: {LOCAL_TIME_UNRESOLVED}',
            details={'unresolved_times': issues, **(invalid if invalid_duration_dates else {})})
    require(not invalid_duration_dates, 'SERIES_DURATION_INVALID', _refused_dates(invalid_duration_dates, reasons), details=invalid)


def _refused_dates(dates, reasons):
    """The first refused date with its reason, how many more there are, and what to do."""
    if not dates:
        return ''
    first, more = date.fromisoformat(str(dates[0])), len(dates) - 1
    why = reasons.get(first.isoformat(), 'This date does not fit the duty type.')
    others = f' {more} more {"date does" if more == 1 else "dates do"} not fit.' if more else ''
    return f'{day_words(first)}: {why}{others} Change the weekly hours or exclude {"these dates" if more else "this date"}.'


def resolve_batch(value, zone):
    choices = value.choices if value.choices is not None else [None] * len(value.locals)
    results = [resolve(local, zone, choice, include_unresolved=value.include_unresolved, whole_day=value.whole_day)
               for local, choice in zip(value.locals, choices, strict=True)]
    unresolved = [{'index': index, 'time': result['unresolved']} for index, result in enumerate(results)
                  if 'unresolved' in result]
    return {'instants': [result.get('instant') for result in results], 'timezone': zone,
            **({'unresolved': unresolved} if unresolved else {})}
