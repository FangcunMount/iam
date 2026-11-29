package migration

import (
	"crypto/tls"
	"crypto/x509"
	"database/sql"
	"net"
	"os"
	"testing"
	"time"

	"github.com/FangcunMount/reliable-messaging/message"
	sdkmysql "github.com/FangcunMount/reliable-messaging/storage/mysql"
	mysql "github.com/go-sql-driver/mysql"
	"github.com/stretchr/testify/require"
	gormmysql "gorm.io/driver/mysql"
	"gorm.io/gorm"
)

func TestOwnedIAMUpgradeFixture(t *testing.T) {
	const database = "iam_test"
	port := os.Getenv("IAM_TEST_PORT")
	require.Regexp(t, "^[0-9]{1,5}$", port)
	require.Equal(t, "isolated-local-compose", os.Getenv("IAM_TEST_SCOPE"))
	ca, err := os.ReadFile(os.Getenv("IAM_TEST_CA"))
	require.NoError(t, err)
	roots := x509.NewCertPool()
	require.True(t, roots.AppendCertsFromPEM(ca))
	require.NoError(t, mysql.RegisterTLSConfig("iam-upgrade-fixture", &tls.Config{RootCAs: roots, ServerName: "127.0.0.1", MinVersion: tls.VersionTLS12}))
	cfg := mysql.NewConfig()
	cfg.User, cfg.Passwd = "bootstrap_fixture", os.Getenv("IAM_TEST_MIGRATE_PASSWORD")
	cfg.Net, cfg.Addr, cfg.DBName = "tcp", net.JoinHostPort("127.0.0.1", port), database
	cfg.TLSConfig = "iam-upgrade-fixture"
	cfg.ParseTime, cfg.MultiStatements = true, true
	pool, err := sql.Open("mysql", cfg.FormatDSN())
	require.NoError(t, err)
	t.Cleanup(func() { require.NoError(t, pool.Close()) })
	require.NoError(t, pool.PingContext(t.Context()))
	var identity string
	require.NoError(t, pool.QueryRowContext(t.Context(), "SELECT @@server_uuid").Scan(&identity))
	require.Equal(t, os.Getenv("IAM_TEST_SERVER_UUID"), identity)
	newMigrator := func() *Migrator {
		migrationPool, err := sql.Open("mysql", cfg.FormatDSN())
		require.NoError(t, err)
		t.Cleanup(func() { _ = migrationPool.Close() })
		return NewMigrator(migrationPool, &Config{Enabled: true, Database: database})
	}
	switch os.Getenv("IAM_TEST_STAGE") {
	case "44":
		var tables int
		require.NoError(t, pool.QueryRowContext(t.Context(), "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()").Scan(&tables))
		require.Zero(t, tables)
		db, err := gorm.Open(gormmysql.New(gormmysql.Config{Conn: pool}), &gorm.Config{})
		require.NoError(t, err)
		for _, stage := range freshStagesForTest(t, db) {
			version, changed, err := newMigrator().RunTo(stage.Version)
			require.NoError(t, err)
			require.True(t, changed)
			require.Equal(t, stage.Version, version)
			require.NoError(t, stage.Prepare())
		}
		version, changed, err := newMigrator().RunTo(44)
		require.NoError(t, err)
		require.True(t, changed)
		require.EqualValues(t, 44, version)
		var publishedCandidate int
		require.NoError(t, pool.QueryRowContext(t.Context(), "SELECT COUNT(*) FROM domain_event_outbox WHERE status='pending' AND event_type='iam.authz.version_changed.v2'").Scan(&publishedCandidate))
		require.Equal(t, 2, publishedCandidate)
		// Reconstruct the installed legacy state with terminal fixture records.
		result, err := pool.ExecContext(t.Context(), "UPDATE domain_event_outbox SET status='published',published_at=UTC_TIMESTAMP(3),attempt_count=1 WHERE status='pending'")
		require.NoError(t, err)
		rows, err := result.RowsAffected()
		require.NoError(t, err)
		require.EqualValues(t, 2, rows)
		intent, err := message.New(message.Input{Producer: "iam", ID: "legacy-standard-fixture-44", Destination: "iam.authz.version.v2", EventType: "iam.authz.version_changed.v2", SchemaVersion: "v2", Scope: "scope:global", ContentType: "application/json", OccurredAt: "2026-11-10T00:00:00Z", Payload: []byte("{ \"version\": 4 }")})
		require.NoError(t, err)
		tx, err := pool.BeginTx(t.Context(), nil)
		require.NoError(t, err)
		defer func() { _ = tx.Rollback() }()
		writer, err := sdkmysql.Bind(tx)
		require.NoError(t, err)
		require.NoError(t, writer.Append(t.Context(), intent, time.Now().UTC()))
		_, err = tx.ExecContext(t.Context(), "UPDATE rm_outbox SET state='published',transport_confirmed_at=UTC_TIMESTAMP(6),version=1,attempt_count=1 WHERE message_id=?", intent.Input().ID)
		require.NoError(t, err)
		require.NoError(t, tx.Commit())
	case "45":
		var before uint
		var dirty bool
		require.NoError(t, pool.QueryRowContext(t.Context(), "SELECT version,dirty FROM schema_migrations").Scan(&before, &dirty))
		require.EqualValues(t, 44, before)
		require.False(t, dirty)
		version, changed, err := newMigrator().Run()
		require.NoError(t, err)
		require.True(t, changed)
		require.EqualValues(t, 45, version)
	default:
		t.Fatal("explicit owned fixture phase required")
	}
	t.Log("IAM_OWNED_UPGRADE_PHASE_COMPLETE", os.Getenv("IAM_TEST_STAGE"))
}
