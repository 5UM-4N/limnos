// Flight SQL's catalog browsing calls (GetCatalogs, GetDbSchemas, GetTables, GetTableTypes),
// which BI tools and ADBC's GetObjects use to list what can be queried. Each answers from the
// caller's view of the catalog: the private catalog of what their grants let them read (see
// catalog.go), or the Quack server's own for the break-glass token.
package main

import (
	"context"
	"database/sql"
	"database/sql/driver"

	"github.com/apache/arrow-go/v18/arrow"
	"github.com/apache/arrow-go/v18/arrow/array"
	"github.com/apache/arrow-go/v18/arrow/flight"
	"github.com/apache/arrow-go/v18/arrow/flight/flightsql"
	"github.com/apache/arrow-go/v18/arrow/flight/flightsql/schema_ref"
	"github.com/apache/arrow-go/v18/arrow/memory"
	duckdb "github.com/duckdb/duckdb-go/v2"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Schemas a caller can browse: an empty main (every catalog has one, the private catalog's own
// memory database too) is left out, as are DuckDB's internal catalogs.
const visibleSchemas = `SELECT catalog_name, schema_name FROM information_schema.schemata s
	WHERE catalog_name NOT IN ('system', 'temp') AND (schema_name <> 'main' OR EXISTS (
	  SELECT 1 FROM information_schema.tables t WHERE t.table_catalog = s.catalog_name AND t.table_schema = s.schema_name))`

func (s *server) GetFlightInfoCatalogs(_ context.Context, d *flight.FlightDescriptor) (*flight.FlightInfo, error) {
	return commandInfo(d, schema_ref.Catalogs)
}

func (s *server) DoGetCatalogs(ctx context.Context) (*arrow.Schema, <-chan flight.StreamChunk, error) {
	return s.browse(ctx, func(conn *sql.Conn) (arrow.RecordBatch, error) { return catalogsOf(ctx, conn) })
}

func (s *server) GetFlightInfoSchemas(_ context.Context, _ flightsql.GetDBSchemas, d *flight.FlightDescriptor) (*flight.FlightInfo, error) {
	return commandInfo(d, schema_ref.DBSchemas)
}

func (s *server) DoGetDBSchemas(ctx context.Context, cmd flightsql.GetDBSchemas) (*arrow.Schema, <-chan flight.StreamChunk, error) {
	return s.browse(ctx, func(conn *sql.Conn) (arrow.RecordBatch, error) {
		return schemasOf(ctx, conn, cmd.GetCatalog(), cmd.GetDBSchemaFilterPattern())
	})
}

func (s *server) GetFlightInfoTables(_ context.Context, cmd flightsql.GetTables, d *flight.FlightDescriptor) (*flight.FlightInfo, error) {
	if cmd.GetIncludeSchema() {
		return commandInfo(d, schema_ref.TablesWithIncludedSchema)
	}
	return commandInfo(d, schema_ref.Tables)
}

func (s *server) DoGetTables(ctx context.Context, cmd flightsql.GetTables) (*arrow.Schema, <-chan flight.StreamChunk, error) {
	return s.browse(ctx, func(conn *sql.Conn) (arrow.RecordBatch, error) { return tablesOf(ctx, conn, cmd) })
}

func (s *server) GetFlightInfoTableTypes(_ context.Context, d *flight.FlightDescriptor) (*flight.FlightInfo, error) {
	return commandInfo(d, schema_ref.TableTypes)
}

// DoGetTableTypes lists the table_type values GetTables returns, as DuckDB's information_schema
// names them. They say nothing about the lake, so they need no grant.
func (s *server) DoGetTableTypes(context.Context) (*arrow.Schema, <-chan flight.StreamChunk, error) {
	return one(build(schema_ref.TableTypes, [][]any{{"BASE TABLE"}, {"VIEW"}}))
}

// commandInfo hands out a ticket that is the command itself, so DoGet sees the same filters.
func commandInfo(d *flight.FlightDescriptor, schema *arrow.Schema) (*flight.FlightInfo, error) {
	return &flight.FlightInfo{
		FlightDescriptor: d,
		Endpoint:         []*flight.FlightEndpoint{{Ticket: &flight.Ticket{Ticket: d.Cmd}}},
		Schema:           flight.SerializeSchema(schema, memory.DefaultAllocator),
		TotalRecords:     -1,
		TotalBytes:       -1,
	}, nil
}

// browse runs fn on the caller's view of the catalog and streams its one record batch.
func (s *server) browse(ctx context.Context, fn func(*sql.Conn) (arrow.RecordBatch, error)) (*arrow.Schema, <-chan flight.StreamChunk, error) {
	var rec arrow.RecordBatch
	err := s.session(ctx, "", func(conn *sql.Conn) error { // metadata: any server, never pinned
		p := caller(ctx)
		if p == nil {
			return status.Error(codes.Unauthenticated, "missing or invalid token")
		}
		if !p.admin {
			local, done, err := privateCatalog(ctx, conn, p)
			if err != nil {
				return err
			}
			defer done()
			conn = local
		}
		var err error
		rec, err = fn(conn)
		return err
	})
	if err != nil {
		return nil, nil, grpcError(err)
	}
	return one(rec)
}

func catalogsOf(ctx context.Context, conn *sql.Conn) (arrow.RecordBatch, error) {
	rows, err := texts(ctx, conn, "SELECT DISTINCT catalog_name FROM ("+visibleSchemas+") ORDER BY 1")
	if err != nil {
		return nil, err
	}
	return build(schema_ref.Catalogs, rows), nil
}

func schemasOf(ctx context.Context, conn *sql.Conn, catalog, pattern *string) (arrow.RecordBatch, error) {
	q := "SELECT * FROM (" + visibleSchemas + ") WHERE true"
	if catalog != nil {
		q += " AND catalog_name = " + quote(*catalog)
	}
	if pattern != nil {
		q += " AND schema_name LIKE " + quote(*pattern)
	}
	rows, err := texts(ctx, conn, q+" ORDER BY 1, 2")
	if err != nil {
		return nil, err
	}
	return build(schema_ref.DBSchemas, rows), nil
}

// tablesOf answers GetTables. With include_schema, each table's Arrow schema comes from a
// LIMIT 0 query of it, on the same view of the catalog (so on the private one, it reads no data).
func tablesOf(ctx context.Context, conn *sql.Conn, cmd flightsql.GetTables) (arrow.RecordBatch, error) {
	q := `SELECT table_catalog, table_schema, table_name, table_type FROM information_schema.tables
		WHERE table_catalog NOT IN ('system', 'temp')`
	if c := cmd.GetCatalog(); c != nil {
		q += " AND table_catalog = " + quote(*c)
	}
	if p := cmd.GetDBSchemaFilterPattern(); p != nil {
		q += " AND table_schema LIKE " + quote(*p)
	}
	if p := cmd.GetTableNameFilterPattern(); p != nil {
		q += " AND table_name LIKE " + quote(*p)
	}
	if types := cmd.GetTableTypes(); len(types) > 0 {
		q += " AND table_type IN ("
		for i, t := range types {
			if i > 0 {
				q += ", "
			}
			q += quote(t)
		}
		q += ")"
	}
	rows, err := texts(ctx, conn, q+" ORDER BY 1, 2, 3")
	if err != nil {
		return nil, err
	}
	if !cmd.GetIncludeSchema() {
		return build(schema_ref.Tables, rows), nil
	}
	err = conn.Raw(func(dc any) error {
		ar, err := duckdb.NewArrowFromConn(dc.(driver.Conn))
		if err != nil {
			return err
		}
		for i, r := range rows {
			rdr, err := ar.QueryContext(ctx, "SELECT * FROM "+ident(r[0].(string))+"."+ident(r[1].(string))+"."+ident(r[2].(string))+" LIMIT 0")
			if err != nil {
				return err
			}
			rows[i] = append(r, flight.SerializeSchema(rdr.Schema(), memory.DefaultAllocator))
			rdr.Release()
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return build(schema_ref.TablesWithIncludedSchema, rows), nil
}

// texts runs q and returns its rows, every column read as text.
func texts(ctx context.Context, conn *sql.Conn, q string) ([][]any, error) {
	rows, err := conn.QueryContext(ctx, q)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	cols, err := rows.Columns()
	if err != nil {
		return nil, err
	}
	var out [][]any
	for rows.Next() {
		vals := make([]string, len(cols))
		ptrs := make([]any, len(cols))
		for i := range vals {
			ptrs[i] = &vals[i]
		}
		if err := rows.Scan(ptrs...); err != nil {
			return nil, err
		}
		row := make([]any, len(cols))
		for i, v := range vals {
			row[i] = v
		}
		out = append(out, row)
	}
	return out, rows.Err()
}

// build makes a record batch of schema from rows of strings (utf8 columns) and []byte (binary).
func build(schema *arrow.Schema, rows [][]any) arrow.RecordBatch {
	b := array.NewRecordBuilder(memory.DefaultAllocator, schema)
	defer b.Release()
	for _, r := range rows {
		for i, v := range r {
			switch f := b.Field(i).(type) {
			case *array.StringBuilder:
				f.Append(v.(string))
			case *array.BinaryBuilder:
				f.Append(v.([]byte))
			}
		}
	}
	return b.NewRecordBatch()
}

func one(rec arrow.RecordBatch) (*arrow.Schema, <-chan flight.StreamChunk, error) {
	ch := make(chan flight.StreamChunk, 1)
	ch <- flight.StreamChunk{Data: rec}
	close(ch)
	return rec.Schema(), ch, nil
}
