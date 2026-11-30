package process

import (
	"context"
	"fmt"
	"time"

	"github.com/FangcunMount/component-base/pkg/log"
	"github.com/FangcunMount/component-base/pkg/processruntime"
	"github.com/FangcunMount/component-base/pkg/shutdown"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
)

// startRuntimeTasks 启动运行时任务
func (s *apiServer) startRuntimeTasks(lifecycle *processruntime.Lifecycle) error {
	// 如果容器为空，则返回
	if s.container == nil {
		return nil
	}
	// 构建运行时依赖
	deps := s.container.BuildRuntimeDeps()
	if deps.ReliableMessaging != nil {
		if err := deps.ReliableMessaging.Start(context.Background()); err != nil {
			return err
		}
	}
	// 定义停止旋转调度器函数
	var stopRotationScheduler func() error
	if deps.RotationScheduler != nil {
		// 获取旋转调度器
		scheduler := deps.RotationScheduler
		// 启动旋转调度器
		go func() {
			if err := scheduler.Start(context.Background()); err != nil {
				log.Errorf("failed to start key rotation scheduler: %v", err)
			}
		}()

		// 定义停止旋转调度器函数
		stopRotationScheduler = func() error {
			if scheduler.IsRunning() {
				// 停止旋转调度器
				return scheduler.Stop()
			}
			// 返回 nil
			return nil
		}
		// 记录旋转调度器初始化信息
		log.Infow("Key rotation scheduler initialized", "description", "periodic key rotation scheduler started")
	}
	if sync := deps.AuthzPolicySync; sync != nil {
		if deps.PolicySyncDrain != nil {
			startAuthzPolicySync(nil, sync) // SDK close is a database resource gate below.
		} else {
			startAuthzPolicySync(lifecycle, sync)
		}
	}
	// 如果生命周期不为空，且停止旋转调度器不为空，则添加关闭钩子
	if lifecycle != nil && stopRotationScheduler != nil {
		// 添加关闭钩子
		lifecycle.AddShutdownHook("stop key rotation scheduler", stopRotationScheduler)
	}
	return nil
}

type authzPolicySyncRuntime interface {
	Start(context.Context) error
	Stop() error
}

type authzPolicySyncChannelReporter interface {
	Channel() string
}

func startAuthzPolicySync(lifecycle *processruntime.Lifecycle, sync authzPolicySyncRuntime) {
	if sync == nil {
		return
	}
	if err := sync.Start(context.Background()); err != nil {
		log.Errorf("failed to start authz policy sync subscriber: %v", err)
		return
	}
	if lifecycle != nil {
		lifecycle.AddShutdownHook("stop authz policy sync subscriber", sync.Stop)
	}
	channel := "unknown"
	if reporter, ok := sync.(authzPolicySyncChannelReporter); ok {
		channel = reporter.Channel()
	}
	log.Infow("Authz policy sync subscriber initialized", "topic", "iam.authz.version.v2", "channel", channel)
}

// registerShutdownCallbacks 注册关闭回调
func (s *apiServer) registerShutdownCallbacks(lifecycle processruntime.Lifecycle) {
	deps := s.buildShutdownSequenceDeps(lifecycle)
	var run func() error
	if deps.transactionMode {
		closer := newTransactionShutdown(deps)
		s.transactionShutdown = closer
		run = func() error {
			if deps.reliableShutdownTimeout <= 0 {
				return fmt.Errorf("transaction shutdown timeout required")
			}
			ctx, cancel := context.WithTimeout(context.Background(), deps.reliableShutdownTimeout)
			defer cancel()
			return closer.Close(ctx)
		}
	} else {
		run = func() error { return runShutdownSequence(deps) }
	}
	s.gs.AddShutdownCallback(shutdown.ShutdownFunc(func(string) error {
		if err := run(); err != nil {
			return err
		}
		log.Info("🏗️  Hexagonal Architecture server shutdown complete")
		return nil
	}))
}

// shutdownSequenceDeps 关闭序列依赖
type shutdownSequenceDeps struct {
	transactionMode         bool
	stopReliable            func(context.Context) error
	stopPolicySync          func(context.Context) error
	reliableShutdownTimeout time.Duration
	lifecycle               processruntime.Lifecycle
	beginDrain              func()
	drainDelay              time.Duration
	waitDrain               func(time.Duration)
	suggestCleanup          func() error // 清理建议模块
	identityCleanup         func() error
	closeDatabase           func() error // 关闭数据库
	closeHTTP               func() error // 关闭 HTTP 服务器
	closeGRPC               func() error // 关闭 GRPC 服务器
}

// buildShutdownSequenceDeps 构建关闭序列依赖
func (s *apiServer) buildShutdownSequenceDeps(lifecycle processruntime.Lifecycle) shutdownSequenceDeps {
	deps := shutdownSequenceDeps{lifecycle: lifecycle}
	if s != nil && s.cfg != nil && s.cfg.Options != nil {
		deps.transactionMode = len(s.cfg.Messaging.Transactions) > 0
	}
	if s == nil { // 如果 API 服务器为空，则返回
		return deps
	}
	if s.container != nil {
		runtimeDeps := s.container.BuildRuntimeDeps()
		if runtimeDeps.ReliableMessaging != nil {
			deps.stopReliable = runtimeDeps.ReliableMessaging.Stop
			deps.reliableShutdownTimeout = runtimeDeps.ReliableShutdownTimeout
		}
		deps.stopPolicySync = runtimeDeps.PolicySyncDrain
		deps.suggestCleanup = runtimeDeps.SuggestCleanup
		deps.identityCleanup = runtimeDeps.IdentityCleanup
		deps.beginDrain = s.container.MarkDraining
		deps.drainDelay = s.container.DrainDelay()
	}
	if s.dbManager != nil {
		deps.closeDatabase = s.dbManager.Close // 关闭数据库
	}
	if s.genericAPIServer != nil {
		deps.closeHTTP = func() error {
			if deps.transactionMode {
				return s.genericAPIServer.CloseContext(context.Background())
			}
			s.genericAPIServer.Close() // 关闭 HTTP 服务器
			return nil
		}
	}
	if s.grpcServer != nil {
		previousBeginDrain := deps.beginDrain
		deps.beginDrain = func() {
			if deps.transactionMode {
				s.grpcServer.BeginDrain()
			}
			if previousBeginDrain != nil {
				previousBeginDrain()
			}
			if !deps.transactionMode {
				s.grpcServer.SetServingStatus("", healthpb.HealthCheckResponse_NOT_SERVING)
			}
		}
		deps.closeGRPC = func() error {
			// Legacy Close forces Stop after5s and does not join the method handler.
			// The transaction coordinator keeps the real graceful drain alive first.
			if deps.transactionMode {
				s.grpcServer.GracefulStop()
			}
			s.grpcServer.Close() // 关闭 GRPC 服务器
			return nil
		}
	}
	// 返回关闭序列依赖
	return deps
}

// runShutdownSequence 运行关闭序列
func runShutdownSequence(deps shutdownSequenceDeps) error {
	if deps.beginDrain != nil {
		deps.beginDrain()
	}
	if deps.drainDelay > 0 {
		wait := deps.waitDrain
		if wait == nil {
			wait = time.Sleep
		}
		wait(deps.drainDelay)
	}
	if deps.transactionMode {
		return runTransactionShutdownSequence(deps)
	}
	if deps.stopPolicySync != nil {
		if deps.reliableShutdownTimeout <= 0 {
			return fmt.Errorf("policy subscriber shutdown timeout required")
		}
		ctx, cancel := context.WithTimeout(context.Background(), deps.reliableShutdownTimeout)
		err := deps.stopPolicySync(ctx)
		cancel()
		if err != nil {
			return fmt.Errorf("stop policy subscriber before closing MySQL: %w", err)
		}
	}
	// Reliable drain is a resource-close gate, not a best-effort lifecycle hook.
	if deps.stopReliable != nil {
		if deps.reliableShutdownTimeout <= 0 {
			return fmt.Errorf("reliable shutdown timeout required")
		}
		ctx, cancel := context.WithTimeout(context.Background(), deps.reliableShutdownTimeout)
		err := deps.stopReliable(ctx)
		cancel()
		if err != nil {
			log.Errorw("reliable messaging did not drain; host resources retained", "stage", "shutdown")
			return fmt.Errorf("stop reliable messaging before closing resources: %w", err)
		}
	}
	// 运行生命周期
	deps.lifecycle.Run(func(name string, err error) {
		log.Errorf("Failed to run shutdown hook %q: %v", name, err)
	})
	// 运行关闭序列步骤
	runShutdownStep("cleanup suggest module", deps.suggestCleanup)
	runShutdownStep("cleanup identity module", deps.identityCleanup)
	runShutdownStep("close database connections", deps.closeDatabase)
	runShutdownStep("close HTTP server", deps.closeHTTP) // 运行关闭 HTTP 服务器
	runShutdownStep("close gRPC server", deps.closeGRPC) // 运行关闭 GRPC 服务器
	return nil
}

// runShutdownStep 运行关闭序列步骤
func runShutdownStep(name string, run func() error) {
	if run == nil { // 如果运行函数为空，则返回
		return
	}
	if err := run(); err != nil { // 如果运行函数返回错误，则记录错误
		log.Errorf("Failed to %s: %v", name, err)
	}
}
