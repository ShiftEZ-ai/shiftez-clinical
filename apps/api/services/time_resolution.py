"""Resolve a save's local wall times in the department timezone together."""
from datetime import date

from apps.api.errors import Problem, require
from packages.domain.time import LOCAL_TIME_UNRESOLVED, LocalTimeChoiceMismatch, LocalTimeUnresolved, local_stamp


def resolve(local, zone, choice=None, *, include_unresolved=False):
    require(len(local) == 16 and local[10] == 'T', 'LOCAL_TIME_INVALID',
            'Use a complete local date and minute')
    try:
        try:
            return {'instant': local_stamp(date.fromisoformat(local[:10]), local[11:], zone, choice).isoformat()}
        except LocalTimeChoiceMismatch as error:
            raise Problem(422, 'VALUE_INVALID', str(error),
                          error.unresolved.details() if error.unresolved else None) from error
        except LocalTimeUnresolved as error:
            details = error.details()
            if include_unresolved:
                return {'unresolved': details}
            raise Problem(422, 'VALUE_INVALID', str(error), details) from error
    except OverflowError:
        raise ValueError('Dated instants must be representable in UTC') from None


def require_series_times(issues, invalid_duration_dates):
    require(not issues, 'SERIES_TIME_UNRESOLVED',
            f'Cannot expand recurring template: {LOCAL_TIME_UNRESOLVED}',
            details={'unresolved_times': issues, **({'invalid_duration_dates': invalid_duration_dates}
                                                    if invalid_duration_dates else {})})
    require(not invalid_duration_dates, 'SERIES_DURATION_INVALID',
            'The occurrence must match the configured duty duration and elapsed limit. Exclude the affected date or change the template.',
            details={'invalid_duration_dates': invalid_duration_dates})


def resolve_batch(value, zone):
    choices = value.choices if value.choices is not None else [None] * len(value.locals)
    results = [resolve(local, zone, choice, include_unresolved=value.include_unresolved)
               for local, choice in zip(value.locals, choices, strict=True)]
    unresolved = [{'index': index, 'time': result['unresolved']} for index, result in enumerate(results)
                  if 'unresolved' in result]
    return {'instants': [result.get('instant') for result in results], 'timezone': zone,
            **({'unresolved': unresolved} if unresolved else {})}
