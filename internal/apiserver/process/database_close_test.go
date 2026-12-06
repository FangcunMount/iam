package process

import (
	"context"
	"crypto/tls"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"syscall"
	"testing"
	"time"

	"github.com/FangcunMount/component-base/pkg/database"
	"github.com/alicebob/miniredis/v2"
	"github.com/stretchr/testify/require"
)

type mysqlCloseObserver struct {
	order *[]string
	err   error
}

func (w mysqlCloseObserver) Connect() error                    { return nil }
func (w mysqlCloseObserver) HealthCheck(context.Context) error { return nil }
func (w mysqlCloseObserver) GetClient() interface{}            { return nil }
func (w mysqlCloseObserver) Type() database.DatabaseType       { return database.MySQL }
func (w mysqlCloseObserver) Close() error {
	*w.order = append(*w.order, "mysql")
	return w.err
}

func TestTransactionShutdownPreservesRedisAndMySQLCloseErrors(t *testing.T) {
	for _, tc := range []struct {
		name  string
		reset bool
		mysql error
	}{
		{name: "clean"},
		{name: "redis-tls-reset", reset: true},
		{name: "redis-reset-and-mysql-failure", reset: true, mysql: errors.New("fixture mysql close failure")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			backend := miniredis.RunT(t)
			certSource := httptest.NewTLSServer(http.NotFoundHandler())
			t.Cleanup(certSource.Close)
			listener, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
			require.NoError(t, err)
			t.Cleanup(func() { _ = listener.Close() })
			upstream, err := net.DialTimeout("tcp", backend.Addr(), time.Second)
			require.NoError(t, err)
			t.Cleanup(func() { _ = upstream.Close() })
			tcpClient := make(chan *net.TCPConn, 1)
			relayDone := make(chan struct{})
			go func() {
				defer close(relayDone)
				peer, err := listener.AcceptTCP()
				if err != nil {
					return
				}
				defer func() { _ = peer.Close() }()
				tcpClient <- peer
				secured := tls.Server(peer, &tls.Config{Certificates: certSource.TLS.Certificates})
				requestDone := make(chan struct{})
				go func() {
					defer close(requestDone)
					_, _ = io.Copy(upstream, secured)
				}()
				_, _ = io.Copy(secured, upstream)
				_ = peer.Close()
				<-requestDone
			}()
			t.Cleanup(func() {
				_ = listener.Close()
				_ = upstream.Close()
				select {
				case <-relayDone:
				case <-time.After(2 * time.Second):
					t.Error("TLS relay did not terminate")
				}
			})
			caches := database.NewNamedRedisRegistry(&database.RedisConfig{
				Addrs: []string{listener.Addr().String()}, UseSSL: true, SSLInsecureSkipVerify: true,
				MaxActive: 1, MaxIdle: 1, DialTimeout: 2, ReadTimeout: 2, WriteTimeout: 2,
			}, nil)
			require.NoError(t, caches.Connect())
			t.Cleanup(func() { _ = caches.Close() })
			client, err := caches.GetClient("")
			require.NoError(t, err)
			require.NoError(t, client.Set(context.Background(), "isolated:retention", "preserved", 0).Err())
			peer := <-tcpClient
			if tc.reset {
				require.NoError(t, peer.SetLinger(0))
				require.NoError(t, peer.Close())
				// Allow the loopback reset to reach the client socket before TLS Close.
				time.Sleep(30 * time.Millisecond)
			}
			var order []string
			manager := &DatabaseManager{registry: database.NewRegistry(), cacheRegistry: caches}
			require.NoError(t, manager.registry.Register(database.MySQL, nil, mysqlCloseObserver{order: &order, err: tc.mysql}))
			err = runShutdownSequence(shutdownSequenceDeps{
				transactionMode: true,
				closeHTTP:       func() error { order = append(order, "http"); return nil },
				closeGRPC:       func() error { order = append(order, "grpc"); return nil },
				stopPolicySync: func(context.Context) error {
					order = append(order, "subscriber")
					return nil
				},
				stopReliable: func(context.Context) error {
					order = append(order, "checker")
					return nil
				},
				closeDatabase: manager.Close,
			})
			require.Equal(t, []string{"http", "grpc", "subscriber", "checker", "mysql"}, order)
			got, readErr := backend.Get("isolated:retention")
			require.NoError(t, readErr)
			require.Equal(t, "preserved", got)
			switch {
			case tc.mysql != nil:
				require.ErrorIs(t, err, tc.mysql)
				require.True(t, errors.Is(err, syscall.ECONNRESET) || errors.Is(err, syscall.EPIPE), "%v", err)
				require.ErrorContains(t, err, "close default redis: tls: failed to send closeNotify alert")
			case tc.reset:
				require.ErrorContains(t, err, "transaction shutdown database connections: close Redis connections: close default redis: tls: failed to send closeNotify alert")
				var writeErr *net.OpError
				require.ErrorAs(t, err, &writeErr)
				require.Equal(t, "write", writeErr.Op)
				require.True(t, errors.Is(err, syscall.ECONNRESET) || errors.Is(err, syscall.EPIPE), "%v", err)
			default:
				require.NoError(t, err)
			}
			t.Logf("phase order: %v; result: %v; Redis record preserved", order, err)
		})
	}
}
