package process

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/FangcunMount/component-base/pkg/processruntime"
	identityv2 "github.com/FangcunMount/iam/v5/api/grpc/iam/identity/v2"
	profile "github.com/FangcunMount/iam/v5/internal/apiserver/application/identity/profile"
	profilelink "github.com/FangcunMount/iam/v5/internal/apiserver/application/identity/profilelink"
	apiserverconfig "github.com/FangcunMount/iam/v5/internal/apiserver/config"
	"github.com/FangcunMount/iam/v5/internal/apiserver/options"
	identity "github.com/FangcunMount/iam/v5/internal/apiserver/transport/grpc/service/identity"
	grpcpkg "github.com/FangcunMount/iam/v5/internal/pkg/grpc"
	"github.com/FangcunMount/iam/v5/internal/pkg/meta"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
	reflectionv1 "google.golang.org/grpc/reflection/grpc_reflection_v1"
	reflectionpb "google.golang.org/grpc/reflection/grpc_reflection_v1alpha"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
)

type pendingProfileWrite struct {
	profile.MyProfiles
	calls            atomic.Int32
	entered, release chan struct{}
}

func (p *pendingProfileWrite) Create(ctx context.Context, user meta.ID, dto profile.CreateProfileDTO) (*profile.CreatedProfileResult, error) {
	if p.calls.Add(1) == 1 {
		close(p.entered)
		select {
		case <-p.release:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return &profile.CreatedProfileResult{
		Profile:     &profile.ProfileResult{ID: "200", Name: dto.Name},
		ProfileLink: &profilelink.ProfileLinkResult{ID: 300, ProfileID: "200", UserID: user.String()},
	}, nil
}

func TestTransactionDrainRejectsNewProfileWhileHTTPStillActive(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()

	httpActive, finishHTTP, httpClosing := make(chan struct{}), make(chan struct{}), make(chan struct{})
	var releaseHTTP sync.Once
	httpServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		close(httpActive)
		<-finishHTTP
		w.WriteHeader(http.StatusNoContent)
	}))
	defer httpServer.Close()
	defer releaseHTTP.Do(func() { close(finishHTTP) })
	httpServer.Config.RegisterOnShutdown(func() { close(httpClosing) })
	httpResult := make(chan error, 1)
	go func() {
		response, err := httpServer.Client().Get(httpServer.URL)
		if err == nil {
			response.Body.Close()
		}
		httpResult <- err
	}()

	listener := bufconn.Listen(1 << 20)
	grpcConfig := grpcpkg.NewConfig()
	grpcConfig.EnableReflection = true
	grpcServer, err := grpcpkg.NewServer(grpcConfig)
	if err != nil {
		t.Fatal(err)
	}
	defer grpcServer.Stop()
	profileWrite := &pendingProfileWrite{entered: make(chan struct{}), release: make(chan struct{})}
	var releaseProfile sync.Once
	defer releaseProfile.Do(func() { close(profileWrite.release) })
	identity.NewService(nil, nil, nil, nil, nil, nil, profileWrite, nil, nil).Register(grpcServer.Server)
	grpcServer.MarkAllServicesServing()
	go grpcServer.Serve(listener)

	connection, err := grpc.NewClient("passthrough:///iam-fixture", grpc.WithTransportCredentials(insecure.NewCredentials()),
		grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) { return listener.DialContext(ctx) }))
	if err != nil {
		t.Fatal(err)
	}
	defer connection.Close()
	healthClient := healthpb.NewHealthClient(connection)
	watch, err := healthClient.Watch(ctx, &healthpb.HealthCheckRequest{})
	if err != nil {
		t.Fatal(err)
	}
	if state, err := watch.Recv(); err != nil || state.GetStatus() != healthpb.HealthCheckResponse_SERVING {
		t.Fatalf("health watch did not begin while serving: %v, %v", state, err)
	}
	reflection, err := reflectionpb.NewServerReflectionClient(connection).ServerReflectionInfo(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if err := reflection.Send(&reflectionpb.ServerReflectionRequest{
		MessageRequest: &reflectionpb.ServerReflectionRequest_ListServices{ListServices: "*"},
	}); err != nil {
		t.Fatal(err)
	}
	if result, err := reflection.Recv(); err != nil || result.GetListServicesResponse() == nil {
		t.Fatalf("diagnostic reflection did not begin while serving: %v, %v", result, err)
	}
	reflectionStable, err := reflectionv1.NewServerReflectionClient(connection).ServerReflectionInfo(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if err := reflectionStable.Send(&reflectionv1.ServerReflectionRequest{
		MessageRequest: &reflectionv1.ServerReflectionRequest_ListServices{ListServices: "*"},
	}); err != nil {
		t.Fatal(err)
	}
	if result, err := reflectionStable.Recv(); err != nil || result.GetListServicesResponse() == nil {
		t.Fatalf("stable diagnostic reflection did not begin while serving: %v, %v", result, err)
	}
	profiles := identityv2.NewProfileCommandClient(connection)
	request := &identityv2.CreateProfileRequest{UserId: "100", LegalName: "fixture"}
	previous := make(chan error, 1)
	go func() {
		_, err := profiles.CreateProfile(ctx, request)
		previous <- err
	}()
	for _, ready := range []<-chan struct{}{httpActive, profileWrite.entered} {
		select {
		case <-ready:
		case <-ctx.Done():
			t.Fatal("pre-existing HTTP or gRPC request never entered")
		}
	}

	opts := options.NewOptions()
	opts.Messaging.Transactions = map[string]options.TransactionOptions{"iam.mysql": {}}
	host := &apiServer{cfg: &apiserverconfig.Config{Options: opts}, grpcServer: grpcServer}
	deps := host.buildShutdownSequenceDeps(processruntime.Lifecycle{})
	deps.closeHTTP = func() error { return httpServer.Config.Shutdown(ctx) }
	var closedMySQL atomic.Bool
	deps.closeDatabase = func() error { closedMySQL.Store(true); return nil }
	closer := newTransactionShutdown(deps)
	finished := make(chan error, 1)
	go func() { finished <- closer.Close(ctx) }()

	select {
	case <-httpClosing:
	case <-ctx.Done():
		t.Fatal("HTTP shutdown did not begin")
	}
	if _, err := profiles.CreateProfile(ctx, request); status.Code(err) != codes.Unavailable {
		t.Fatalf("expected new write to be refused during HTTP drain, got %v", err)
	}
	newWatch, err := healthClient.Watch(ctx, &healthpb.HealthCheckRequest{})
	if err == nil {
		_, err = newWatch.Recv()
	}
	if status.Code(err) != codes.Unavailable {
		t.Fatalf("expected new health watch to be refused during drain, got %v", err)
	}
	watchEnded := make(chan error, 1)
	go func() {
		for {
			if _, err := watch.Recv(); err != nil {
				watchEnded <- err
				return
			}
		}
	}()
	select {
	case err := <-watchEnded:
		if status.Code(err) != codes.Canceled {
			t.Fatalf("expected existing health watch to be canceled, got %v", err)
		}
	case <-ctx.Done():
		t.Fatal("existing health watch did not end after admission closed")
	}
	// Diagnostic streams end while the already admitted Profile and HTTP requests are still active.
	if _, err := reflection.Recv(); status.Code(err) != codes.Canceled {
		t.Fatalf("expected existing reflection to end when draining, got %v", err)
	}
	if _, err := reflectionStable.Recv(); status.Code(err) != codes.Canceled {
		t.Fatalf("expected existing stable reflection to end when draining, got %v", err)
	}
	stream, err := reflectionpb.NewServerReflectionClient(connection).ServerReflectionInfo(ctx)
	if err != nil {
		if status.Code(err) != codes.Unavailable {
			t.Fatalf("unexpected stream error during drain: %v", err)
		}
	} else {
		// The transport may report refusal only on the first receive.
		_ = stream.Send(&reflectionpb.ServerReflectionRequest{
			MessageRequest: &reflectionpb.ServerReflectionRequest_ListServices{ListServices: "*"},
		})
		if _, err := stream.Recv(); status.Code(err) != codes.Unavailable {
			t.Fatalf("expected new stream to be refused during drain, got %v", err)
		}
	}
	if profileWrite.calls.Load() != 1 || closedMySQL.Load() {
		t.Fatal("drain admitted a new write or closed MySQL too early")
	}
	for _, service := range []string{"", "iam.identity.v2.ProfileCommand"} {
		result, err := healthClient.Check(ctx, &healthpb.HealthCheckRequest{Service: service})
		if err != nil || result.GetStatus() != healthpb.HealthCheckResponse_NOT_SERVING {
			t.Fatalf("expected health to show NOT_SERVING for %q, got %v, %v", service, result, err)
		}
	}

	releaseProfile.Do(func() { close(profileWrite.release) })
	if err := <-previous; err != nil {
		t.Fatalf("already admitted gRPC handler failed: %v", err)
	}
	releaseHTTP.Do(func() { close(finishHTTP) })
	if err := <-httpResult; err != nil {
		t.Fatalf("already admitted HTTP handler failed: %v", err)
	}
	if err := <-finished; err != nil || !closedMySQL.Load() {
		t.Fatalf("drain did not finish: %v", err)
	}
}
