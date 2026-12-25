use jalali_calendar::JalaliDate;

const PERSIAN_MONTHS: [&str; 12] = [
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
];
const ENGLISH_MONTHS: [&str; 12] = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct CalendarDate {
    year: i32,
    month: u32,
    day: u32,
    jalali: bool,
}

/// Parse a publication date as Unix seconds. Supports ISO/Gregorian metadata,
/// Jalali numeric dates, Persian month names, and ISO timezone offsets.
pub fn parse_date(input: &str) -> Option<i64> {
    let normalized = normalize_digits(input);
    let value = normalized.trim();
    if value.is_empty() || value.len() > 256 {
        return None;
    }

    let (date, consumed) = parse_numeric_prefix(value).or_else(|| parse_named_month(value))?;
    let (year, month, day) = if date.jalali {
        JalaliDate::new(date.year, date.month, date.day)
            .ok()?
            .to_gregorian()
    } else {
        // This validating conversion rejects impossible Gregorian dates.
        JalaliDate::from_gregorian(date.year, date.month, date.day).ok()?;
        (date.year, date.month, date.day)
    };
    let days = days_from_civil(year, month, day)?;
    let mut seconds = days.checked_mul(86_400)?;

    let remainder = value.get(consumed..).unwrap_or("").trim_start();
    if let Some(time) = parse_time(remainder) {
        seconds = seconds.checked_add(time.local_seconds)?;
        seconds = seconds.checked_sub(time.utc_offset_seconds)?;
    }
    Some(seconds)
}

fn normalize_digits(input: &str) -> String {
    input
        .chars()
        .map(|ch| match ch {
            '۰'..='۹' => char::from(b'0' + (ch as u32 - '۰' as u32) as u8),
            '٠'..='٩' => char::from(b'0' + (ch as u32 - '٠' as u32) as u8),
            'ي' | 'ى' => 'ی',
            'ك' => 'ک',
            '‌' | '‍' => ' ',
            other => other,
        })
        .collect()
}

fn parse_numeric_prefix(value: &str) -> Option<(CalendarDate, usize)> {
    let separator = value.chars().find(|ch| *ch == '-' || *ch == '/')?;
    let mut parts = value.splitn(3, separator);
    let first = parts.next()?;
    let second = parts.next()?;
    let remainder = parts.next()?;
    if !first.chars().all(|ch| ch.is_ascii_digit()) || !second.chars().all(|ch| ch.is_ascii_digit())
    {
        return None;
    }
    let third = remainder.get(0..2)?;
    if !third.chars().all(|ch| ch.is_ascii_digit()) {
        return None;
    }

    let (year, month, day, consumed) = if first.len() == 4 {
        (
            first.parse::<i32>().ok()?,
            second.parse::<u32>().ok()?,
            third.parse::<u32>().ok()?,
            first.len() + second.len() + 2 + 2,
        )
    } else {
        let year = remainder.get(0..4)?.parse::<i32>().ok()?;
        (
            year,
            second.parse::<u32>().ok()?,
            first.parse::<u32>().ok()?,
            first.len() + second.len() + 2 + 4,
        )
    };
    Some((
        CalendarDate {
            year,
            month,
            day,
            jalali: (1300..=1600).contains(&year),
        },
        consumed,
    ))
}
fn parse_named_month(value: &str) -> Option<(CalendarDate, usize)> {
    let normalized = value.replace(',', " ").replace('،', " ");
    let tokens = normalized.split_whitespace().collect::<Vec<_>>();
    if tokens.len() < 3 {
        return None;
    }

    for month_index in 0..tokens.len().min(5) {
        let month_token = tokens[month_index]
            .trim_matches(|ch: char| !ch.is_alphanumeric() && !('آ'..='ی').contains(&ch));
        let persian_month = PERSIAN_MONTHS.iter().position(|name| *name == month_token);
        let month = persian_month.map(|index| (index + 1) as u32).or_else(|| {
            ENGLISH_MONTHS
                .iter()
                .position(|name| *name == month_token.to_ascii_lowercase())
                .map(|index| (index + 1) as u32)
        });
        let Some(month) = month else { continue };
        if month_index == 0 || month_index + 1 >= tokens.len() {
            continue;
        }

        let previous = tokens[month_index - 1];
        let next = tokens[month_index + 1];
        if !previous.chars().all(|ch| ch.is_ascii_digit())
            || !next.chars().all(|ch| ch.is_ascii_digit())
        {
            continue;
        }
        let (year, day) = if previous.len() >= 4 {
            (previous.parse::<i32>().ok()?, next.parse::<u32>().ok()?)
        } else {
            (next.parse::<i32>().ok()?, previous.parse::<u32>().ok()?)
        };
        let year_token = if previous.len() >= 4 { previous } else { next };
        let consumed = normalized.find(year_token)? + year_token.len();
        return Some((
            CalendarDate {
                year,
                month,
                day,
                jalali: persian_month.is_some() && (1300..=1600).contains(&year),
            },
            consumed,
        ));
    }
    None
}
#[derive(Clone, Copy)]
struct ParsedTime {
    local_seconds: i64,
    utc_offset_seconds: i64,
}

fn parse_time(remainder: &str) -> Option<ParsedTime> {
    let remainder =
        remainder.trim_start_matches(|ch: char| ch == 'T' || ch == 't' || ch.is_whitespace());
    let bytes = remainder.as_bytes();
    if bytes.len() < 5 || !bytes[0].is_ascii_digit() || bytes.get(2) != Some(&b':') {
        return None;
    }
    let hour = remainder.get(0..2)?.parse::<i64>().ok()?;
    let minute = remainder.get(3..5)?.parse::<i64>().ok()?;
    let mut consumed = 5;
    let mut second = 0i64;
    if bytes.get(5) == Some(&b':') {
        second = remainder.get(6..8)?.parse::<i64>().ok()?;
        consumed = 8;
    }
    if hour > 23 || minute > 59 || second > 59 {
        return None;
    }

    let tail = remainder.get(consumed..)?.trim_start();
    let offset = if tail.starts_with('Z') || tail.starts_with('z') || tail.is_empty() {
        0
    } else {
        let sign = match tail.as_bytes().first() {
            Some(b'+') => 1,
            Some(b'-') => -1,
            _ => 0,
        };
        if sign == 0 {
            0
        } else {
            let digits = tail.get(1..)?;
            let (hours, minutes) = if let Some((hours, minutes)) = digits.split_once(':') {
                (
                    hours.get(0..2)?.parse::<i64>().ok()?,
                    minutes.get(0..2)?.parse::<i64>().ok()?,
                )
            } else if digits.len() >= 4 {
                (
                    digits.get(0..2)?.parse::<i64>().ok()?,
                    digits.get(2..4)?.parse::<i64>().ok()?,
                )
            } else {
                return None;
            };
            if hours > 14 || minutes > 59 {
                return None;
            }
            sign * (hours * 3600 + minutes * 60)
        }
    };
    Some(ParsedTime {
        local_seconds: hour * 3600 + minute * 60 + second,
        utc_offset_seconds: offset,
    })
}

fn days_from_civil(year: i32, month: u32, day: u32) -> Option<i64> {
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) {
        return None;
    }
    let y = i64::from(year) - i64::from(month <= 2);
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let month = i64::from(month);
    let doy = (153 * (month + if month > 2 { -3 } else { 9 }) + 2) / 5 + i64::from(day) - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    Some(era * 146_097 + doe - 719_468)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_persian_digit_jalali_dates_and_month_names() {
        let date = JalaliDate::new(1404, 1, 2).unwrap().to_unix_timestamp();
        assert_eq!(parse_date("۱۴۰۴/۰۱/۰۲"), Some(date));
        assert_eq!(parse_date("۲ فروردین ۱۴۰۴"), Some(date));
        assert_eq!(parse_date("1404-01-02"), Some(date));
    }

    #[test]
    fn parses_gregorian_iso_and_timezone_offsets() {
        let midnight = parse_date("2026-03-20").unwrap();
        assert_eq!(
            parse_date("2026-03-20T14:30:00+03:30"),
            Some(midnight + 11 * 3600)
        );
        assert_eq!(
            parse_date("2026-03-20T11:00:00Z"),
            Some(midnight + 11 * 3600)
        );
    }

    #[test]
    fn parses_day_month_year_and_english_month_names() {
        let jalali = JalaliDate::new(1404, 1, 2).unwrap().to_unix_timestamp();
        assert_eq!(parse_date("02/01/1404"), Some(jalali));
        assert_eq!(parse_date("1404/01/02"), Some(jalali));
        assert_eq!(parse_date("1404 فروردین 2"), Some(jalali));
        assert_eq!(
            parse_date("2026 March 20"),
            Some(parse_date("2026-03-20").unwrap())
        );
        let gregorian = parse_date("20 March 2026").unwrap();
        assert_eq!(gregorian, parse_date("2026-03-20").unwrap());
    }

    #[test]
    fn rejects_invalid_and_ambiguous_dates() {
        assert_eq!(parse_date("1404/12/30"), None);
        assert_eq!(parse_date("2026-02-29"), None);
        assert_eq!(parse_date("unknown"), None);
        assert_eq!(parse_date(""), None);
    }
}
