// Catalog metadata for callers whose grants are checked. A statement that only reads the catalog
// (SHOW, DESCRIBE, information_schema, duckdb_tables() and the like) runs on a private, empty
// DuckDB holding just the lake schemas, tables and columns the caller may read. So it can show
// nothing beyond the grants, whatever the query, and holds no data to leak.
package main

import (
	"context"
	"database/sql"
	"strings"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Table functions that read only catalog metadata. DuckLake's snapshot functions aren't among
// them: they read the lake's history, which a private catalog can't stand in for.
var catalogFns = setOf("system.main.duckdb_databases", "system.main.duckdb_schemas", "system.main.duckdb_tables",
	"system.main.duckdb_views", "system.main.duckdb_columns", "system.main.duckdb_constraints",
	"system.main.duckdb_indexes", "system.main.pragma_table_info")

// privateCatalog reads the lake's schemas, tables, views and columns over conn (inside the
// statement's transaction, so it sees the same catalog as the plan), keeps what p may read, and
// recreates that, empty, in a new in-memory DuckDB attached as lake. Views become views of
// typed NULLs, so their columns show but not their definitions, which may name other tables.
// Call the returned function once the connection is no longer needed.
func privateCatalog(ctx context.Context, conn *sql.Conn, p *principal) (*sql.Conn, func(), error) {
	ddl := []string{"ATTACH ':memory:' AS lake"}
	schemas := map[string]bool{}
	addSchema := func(s string) {
		if !schemas[s] && s != "main" { // every catalog has main already
			ddl = append(ddl, "CREATE SCHEMA lake."+ident(s))
		}
		schemas[s] = true
	}
	rows, err := conn.QueryContext(ctx, "SELECT schema_name FROM duckdb_schemas() WHERE database_name = 'lake' ORDER BY 1")
	if err != nil {
		return nil, nil, err
	}
	for rows.Next() {
		var s string
		if err := rows.Scan(&s); err != nil {
			rows.Close()
			return nil, nil, err
		}
		if p.may([]string{"lake", s}, false) {
			addSchema(s)
		}
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, nil, err
	}

	rows, err = conn.QueryContext(ctx, `
		SELECT c.schema_name, c.table_name, v.view_name IS NOT NULL, c.column_name, c.data_type
		FROM duckdb_columns() c LEFT JOIN duckdb_views() v
		  ON v.database_name = c.database_name AND v.schema_name = c.schema_name AND v.view_name = c.table_name
		WHERE c.database_name = 'lake' ORDER BY c.schema_name, c.table_name, c.column_index`)
	if err != nil {
		return nil, nil, err
	}
	defer rows.Close()
	var schema, table string // the object being read; "" while skipping one the caller may not read
	var view bool
	var cols []string
	flush := func() {
		if table == "" {
			return
		}
		addSchema(schema) // a table grant shows its schema too
		name := "lake." + ident(schema) + "." + ident(table)
		if view {
			ddl = append(ddl, "CREATE VIEW "+name+" AS SELECT "+strings.Join(cols, ", "))
		} else {
			ddl = append(ddl, "CREATE TABLE "+name+" ("+strings.Join(cols, ", ")+")")
		}
	}
	var lastS, lastT string
	for rows.Next() {
		var s, t, c, typ string
		var v bool
		if err := rows.Scan(&s, &t, &v, &c, &typ); err != nil {
			return nil, nil, err
		}
		if s != lastS || t != lastT {
			flush()
			lastS, lastT, schema, table, view, cols = s, t, "", "", v, nil
			if p.may([]string{"lake", s, t}, false) {
				schema, table = s, t
			}
		}
		if table == "" {
			continue
		}
		if v {
			cols = append(cols, "NULL::"+typ+" AS "+ident(c))
		} else {
			cols = append(cols, ident(c)+" "+typ)
		}
	}
	if err := rows.Err(); err != nil {
		return nil, nil, err
	}
	flush()

	db, err := sql.Open("duckdb", "")
	if err != nil {
		return nil, nil, err
	}
	db.SetMaxOpenConns(1)
	local, err := db.Conn(ctx)
	if err != nil {
		db.Close()
		return nil, nil, err
	}
	release := func() { local.Close(); db.Close() }
	// The caller's SQL runs here, so it gets no files, URLs, extensions or settings either.
	ddl = append(ddl, "SET enable_external_access = false", "SET autoinstall_known_extensions = false",
		"SET autoload_known_extensions = false", "SET lock_configuration = true")
	for _, stmt := range ddl {
		if _, err := local.ExecContext(ctx, stmt); err != nil {
			release()
			return nil, nil, status.Errorf(codes.Internal, "cannot copy the catalog: %v", err)
		}
	}
	return local, release, nil
}

// ident quotes a DuckDB identifier.
func ident(s string) string { return `"` + strings.ReplaceAll(s, `"`, `""`) + `"` }
