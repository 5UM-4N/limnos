package main

// Parameter rendering for prepared statements. Quack refuses bound parameters on a
// CONNECT-ed session, so the gateway writes each bound value into the SQL as a typed
// literal, CAST(<literal> AS <type>), before forwarding it. Only the placeholders are
// replaced: the scanner below follows DuckDB's lexer, so ? and $1 inside strings,
// quoted identifiers, dollar-quoted strings and comments stay as they are. The tests
// check it against DuckDB's own parser and binder.

import (
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/apache/arrow-go/v18/arrow"
	"github.com/apache/arrow-go/v18/arrow/array"
)

// placeholder is one ?, ?N or $N in a query: its byte span and the 0-based parameter it takes.
type placeholder struct{ start, end, param int }

func isDigit(c byte) bool { return '0' <= c && c <= '9' }
func isIdentStart(c byte) bool {
	return c == '_' || c >= 0x80 || 'a' <= c && c <= 'z' || 'A' <= c && c <= 'Z'
}
func isIdentChar(c byte) bool { return isIdentStart(c) || isDigit(c) }

// placeholders finds the parameter placeholders in query, the way DuckDB's lexer does.
func placeholders(q string) ([]placeholder, error) {
	var out []placeholder
	bare, numbered := 0, false
	for i := 0; i < len(q); {
		c := q[i]
		switch {
		case c == '\'' || c == '"':
			end, err := skipQuoted(q, i, false)
			if err != nil {
				return nil, err
			}
			i = end
		case c == '-' && strings.HasPrefix(q[i:], "--"):
			if n := strings.IndexByte(q[i:], '\n'); n >= 0 {
				i += n + 1
			} else {
				i = len(q)
			}
		case c == '/' && strings.HasPrefix(q[i:], "/*"):
			end, err := skipBlockComment(q, i)
			if err != nil {
				return nil, err
			}
			i = end
		case c == '?' && (i+1 == len(q) || !isDigit(q[i+1])):
			out = append(out, placeholder{i, i + 1, bare})
			bare++
			i++
		case (c == '$' || c == '?') && i+1 < len(q) && isDigit(q[i+1]): // $1 or ?1
			j := i + 1
			for j < len(q) && isDigit(q[j]) {
				j++
			}
			n, err := strconv.Atoi(q[i+1 : j])
			if err != nil || n < 1 {
				return nil, fmt.Errorf("invalid parameter %s", q[i:j])
			}
			out = append(out, placeholder{i, j, n - 1})
			numbered = true
			i = j
		case c == '$':
			// $tag$ ... $tag$ is a dollar-quoted string; $name a named parameter.
			j := i + 1
			for j < len(q) && isIdentChar(q[j]) {
				j++
			}
			switch {
			case j < len(q) && q[j] == '$':
				tag := q[i : j+1]
				n := strings.Index(q[j+1:], tag)
				if n < 0 {
					return nil, errors.New("unterminated dollar-quoted string")
				}
				i = j + 1 + n + len(tag)
			case j > i+1:
				return nil, fmt.Errorf("named parameter %s is not supported: use ? or $1", q[i:j])
			default:
				i++
			}
		case isIdentStart(c):
			j := i + 1
			for j < len(q) && (isIdentChar(q[j]) || q[j] == '$') {
				j++
			}
			if j == i+1 && (c == 'e' || c == 'E') && j < len(q) && q[j] == '\'' {
				end, err := skipQuoted(q, j, true) // E'...' takes backslash escapes
				if err != nil {
					return nil, err
				}
				j = end
			}
			i = j
		case isDigit(c):
			for i < len(q) && (isIdentChar(q[i]) || q[i] == '.') {
				i++
			}
		default:
			i++
		}
	}
	if bare > 0 && numbered {
		return nil, errors.New("mixing ? with $N or ?N parameters is not supported")
	}
	return out, nil
}

// skipQuoted returns the index just past the quoted string or identifier starting at i.
// A doubled quote stands for itself; with backslash set, a backslash escapes the next byte.
func skipQuoted(q string, i int, backslash bool) (int, error) {
	quote := q[i]
	for j := i + 1; j < len(q); j++ {
		switch q[j] {
		case '\\':
			if backslash {
				j++
			}
		case quote:
			if j+1 < len(q) && q[j+1] == quote {
				j++
				continue
			}
			return j + 1, nil
		}
	}
	return 0, errors.New("unterminated quoted string or identifier")
}

// skipBlockComment returns the index just past the block comment starting at i.
// Block comments nest, as in PostgreSQL.
func skipBlockComment(q string, i int) (int, error) {
	depth := 0
	for j := i; j+1 < len(q); j++ {
		switch q[j : j+2] {
		case "/*":
			depth++
			j++
		case "*/":
			depth--
			j++
			if depth == 0 {
				return j + 1, nil
			}
		}
	}
	return 0, errors.New("unterminated block comment")
}

// render replaces each placeholder in query with lit(i), the literal for parameter i.
// nparams is the number of parameters supplied; -1 accepts any number.
func render(query string, nparams int, lit func(i int) (string, error)) (string, error) {
	ph, err := placeholders(query)
	if err != nil {
		return "", err
	}
	need := 0
	for _, p := range ph {
		need = max(need, p.param+1)
	}
	if nparams >= 0 && nparams != need {
		return "", fmt.Errorf("the statement takes %d parameter(s) but %d were bound", need, nparams)
	}
	var b strings.Builder
	last := 0
	for _, p := range ph {
		v, err := lit(p.param)
		if err != nil {
			return "", fmt.Errorf("parameter %d: %w", p.param+1, err)
		}
		b.WriteString(query[last:p.start])
		b.WriteByte(' ') // so the literal never runs into the token before it, as in x?
		b.WriteString(v)
		last = p.end
	}
	b.WriteString(query[last:])
	return b.String(), nil
}

// bind renders row of the parameter batch rec into query. A nil rec binds nothing.
func bind(query string, rec arrow.RecordBatch, row int) (string, error) {
	if rec == nil {
		return render(query, 0, nil)
	}
	return render(query, int(rec.NumCols()), func(i int) (string, error) { return literal(rec.Column(i), row) })
}

// withNulls renders NULL for every placeholder, to read a statement's result schema
// before its parameters are known.
func withNulls(query string) (string, error) {
	return render(query, -1, func(int) (string, error) { return "NULL", nil })
}

// literal renders value i of col as CAST(<literal> AS <DuckDB type>).
func literal(col arrow.Array, i int) (string, error) {
	if col.DataType().ID() == arrow.NULL {
		return "NULL", nil
	}
	typ, err := duckType(col.DataType())
	if err != nil {
		return "", err
	}
	if col.IsNull(i) {
		return "CAST(NULL AS " + typ + ")", nil
	}
	var v string
	switch a := col.(type) {
	case *array.Boolean:
		v = strconv.FormatBool(a.Value(i))
	case *array.Int8:
		v = strconv.FormatInt(int64(a.Value(i)), 10)
	case *array.Int16:
		v = strconv.FormatInt(int64(a.Value(i)), 10)
	case *array.Int32:
		v = strconv.FormatInt(int64(a.Value(i)), 10)
	case *array.Int64:
		v = strconv.FormatInt(a.Value(i), 10)
	case *array.Uint8:
		v = strconv.FormatUint(uint64(a.Value(i)), 10)
	case *array.Uint16:
		v = strconv.FormatUint(uint64(a.Value(i)), 10)
	case *array.Uint32:
		v = strconv.FormatUint(uint64(a.Value(i)), 10)
	case *array.Uint64:
		v = strconv.FormatUint(a.Value(i), 10)
	case *array.Float32:
		v = quote(formatFloat(float64(a.Value(i)), 32))
	case *array.Float64:
		v = quote(formatFloat(a.Value(i), 64))
	case *array.Decimal128:
		v = quote(a.Value(i).ToString(a.DataType().(*arrow.Decimal128Type).Scale))
	case *array.String:
		v, err = stringLiteral(a.Value(i))
	case *array.LargeString:
		v, err = stringLiteral(a.Value(i))
	case *array.StringView:
		v, err = stringLiteral(a.Value(i))
	case *array.Binary:
		v = blobLiteral(a.Value(i))
	case *array.LargeBinary:
		v = blobLiteral(a.Value(i))
	case *array.BinaryView:
		v = blobLiteral(a.Value(i))
	case *array.Date32:
		v, err = timeLiteral(a.Value(i).ToTime(), "2006-01-02")
	case *array.Date64:
		v, err = timeLiteral(a.Value(i).ToTime(), "2006-01-02")
	case *array.Timestamp:
		dt := a.DataType().(*arrow.TimestampType)
		if dt.TimeZone != "" {
			v, err = timeLiteral(a.Value(i).ToTime(dt.Unit), "2006-01-02 15:04:05.999999999+00")
		} else {
			v, err = timeLiteral(a.Value(i).ToTime(dt.Unit), "2006-01-02 15:04:05.999999999")
		}
	case *array.Time32:
		v, err = timeLiteral(a.Value(i).ToTime(a.DataType().(*arrow.Time32Type).Unit), "15:04:05.999999999")
	case *array.Time64:
		v, err = timeLiteral(a.Value(i).ToTime(a.DataType().(*arrow.Time64Type).Unit), "15:04:05.999999999")
	default:
		return "", fmt.Errorf("type %s is not supported", col.DataType())
	}
	if err != nil {
		return "", err
	}
	return "CAST(" + v + " AS " + typ + ")", nil
}

// duckType names the DuckDB type for an Arrow parameter type.
// shortcut: scalars only (no lists, structs, maps, intervals or durations); add them when a client needs them.
func duckType(t arrow.DataType) (string, error) {
	switch t := t.(type) {
	case *arrow.BooleanType:
		return "BOOLEAN", nil
	case *arrow.Int8Type:
		return "TINYINT", nil
	case *arrow.Int16Type:
		return "SMALLINT", nil
	case *arrow.Int32Type:
		return "INTEGER", nil
	case *arrow.Int64Type:
		return "BIGINT", nil
	case *arrow.Uint8Type:
		return "UTINYINT", nil
	case *arrow.Uint16Type:
		return "USMALLINT", nil
	case *arrow.Uint32Type:
		return "UINTEGER", nil
	case *arrow.Uint64Type:
		return "UBIGINT", nil
	case *arrow.Float32Type:
		return "FLOAT", nil
	case *arrow.Float64Type:
		return "DOUBLE", nil
	case *arrow.Decimal128Type:
		return fmt.Sprintf("DECIMAL(%d,%d)", t.Precision, t.Scale), nil
	case *arrow.StringType, *arrow.LargeStringType, *arrow.StringViewType:
		return "VARCHAR", nil
	case *arrow.BinaryType, *arrow.LargeBinaryType, *arrow.BinaryViewType:
		return "BLOB", nil
	case *arrow.Date32Type, *arrow.Date64Type:
		return "DATE", nil
	case *arrow.TimestampType:
		if t.TimeZone != "" {
			return "TIMESTAMPTZ", nil
		}
		return map[arrow.TimeUnit]string{arrow.Second: "TIMESTAMP_S", arrow.Millisecond: "TIMESTAMP_MS",
			arrow.Microsecond: "TIMESTAMP", arrow.Nanosecond: "TIMESTAMP_NS"}[t.Unit], nil
	case *arrow.Time32Type, *arrow.Time64Type:
		return "TIME", nil
	}
	return "", fmt.Errorf("type %s is not supported", t)
}

func formatFloat(f float64, bits int) string {
	switch {
	case math.IsNaN(f):
		return "nan"
	case math.IsInf(f, 1):
		return "inf"
	case math.IsInf(f, -1):
		return "-inf"
	}
	return strconv.FormatFloat(f, 'g', -1, bits)
}

// stringLiteral quotes s. DuckDB string literals take no backslash escapes, so doubling
// single quotes is enough. NUL would cut the query short in the C API, so it is refused.
func stringLiteral(s string) (string, error) {
	if !utf8.ValidString(s) {
		return "", errors.New("string is not valid UTF-8")
	}
	if strings.IndexByte(s, 0) >= 0 {
		return "", errors.New("string contains a NUL byte")
	}
	return quote(s), nil
}

// blobLiteral writes every byte as \xHH, which the cast to BLOB decodes.
func blobLiteral(b []byte) string {
	var s strings.Builder
	s.WriteByte('\'')
	for _, c := range b {
		fmt.Fprintf(&s, `\x%02X`, c)
	}
	s.WriteByte('\'')
	return s.String()
}

// timeLiteral formats t in UTC. Years outside 1–9999 have no plain ISO form.
func timeLiteral(t time.Time, layout string) (string, error) {
	t = t.UTC()
	if y := t.Year(); y < 1 || y > 9999 {
		return "", fmt.Errorf("year %d is out of the supported range 1-9999", y)
	}
	return quote(t.Format(layout)), nil
}
