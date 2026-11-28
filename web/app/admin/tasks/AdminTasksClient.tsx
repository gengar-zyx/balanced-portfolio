"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  Activity,
  AlertTriangle,
  Ban,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock,
  Copy,
  Database,
  Download,
  ExternalLink,
  Eye,
  ListChecks,
  Loader2,
  MessageSquare,
  Play,
  RefreshCw,
  RotateCcw,
  Search,
  Send,
  XCircle,
} from "lucide-react";
import { toast } from "sonner";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { LoadingRegion, PageHeaderSkeleton, StatCardsSkeleton, TableSkeleton } from "@/components/ui/loading";
import { Progress } from "@/components/ui/progress";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  api,
  type AdminEtlDatasetItem,
  type AdminEtlRunItem,
  type AdminFeishuCommandItem,
  type AdminFeishuNotificationItem,
  type AdminTaskItem,
  type AdminTasksResponse,
} from "@/lib/api";
import { useAuth } from "@/lib/auth";

const PAGE_SIZE = 30;

const TASK_TYPE_LABELS: Record<string, string> = {
  backtest: "组合回测",
  daily_update: "自动日更",
  ingest_all: "全量行情拉取",
  asset_ingest: "单标的补拉",
  otc_price: "场外衍生品定价",
  ingest: "行情拉取",
  clean: "行情清洗",
  asset_probe: "数据源探测",
};

const DATASET_LABELS: Record<string, string> = {
  a_stock: "A 股个股",
  hk_stock: "港股个股",
  etf: "场内基金（ETF/LOF）",
  fund_nav: "场外基金净值",
};

function taskTypeLabel(taskType: string): string {
  return TASK_TYPE_LABELS[taskType] ?? taskType;
}

function datasetLabel(dataset: string): string {
  return DATASET_LABELS[dataset] ?? dataset;
}

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatTimeOnly(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatDurationMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const min = Math.floor(sec / 60);
  const remSec = Math.round(sec % 60);
  if (min < 60) return `${min}m ${remSec}s`;
  const hr = Math.floor(min / 60);
  const remMin = min % 60;
  return `${hr}h ${remMin}m`;
}

function computeLiveDuration(
  task: Pick<AdminTaskItem, "status" | "created_at" | "started_at" | "duration_ms">,
  nowMs: number | null,
): string {
  if (task.duration_ms != null) return formatDurationMs(task.duration_ms);
  if (nowMs == null) return task.status === "queued" ? "排队中" : task.status === "running" ? "计算中" : "—";
  if (task.status === "running" && task.started_at) {
    const startMs = new Date(task.started_at).getTime();
    if (!Number.isNaN(startMs)) return formatDurationMs(Math.max(0, nowMs - startMs));
  }
  if (task.status === "queued" && task.created_at) {
    const createdMs = new Date(task.created_at).getTime();
    if (!Number.isNaN(createdMs)) return `排队 ${formatDurationMs(Math.max(0, nowMs - createdMs))}`;
  }
  return "—";
}

function TaskStatusBadge({ status }: { status: AdminTaskItem["status"] }) {
  switch (status) {
    case "running":
      return (
        <Badge className="gap-1 bg-primary/15 text-primary border-primary/30 hover:bg-primary/20">
          <Loader2 className="size-3 animate-spin" />
          执行中
        </Badge>
      );
    case "queued":
      return (
        <Badge variant="secondary" className="gap-1">
          <Clock className="size-3" />
          排队中
        </Badge>
      );
    case "success":
      return (
        <Badge variant="outline" className="gap-1 border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300">
          <CheckCircle2 className="size-3" />
          已完成
        </Badge>
      );
    case "failed":
      return (
        <Badge variant="destructive" className="gap-1">
          <XCircle className="size-3" />
          失败
        </Badge>
      );
    case "cancelled":
      return (
        <Badge variant="outline" className="gap-1 text-muted-foreground">
          <Ban className="size-3" />
          已取消
        </Badge>
      );
    default:
      return <Badge variant="outline">{status}</Badge>;
  }
}

function EtlStatusBadge({ status }: { status: string }) {
  switch (status) {
    case "running":
      return (
        <Badge className="gap-1 bg-primary/15 text-primary border-primary/30 hover:bg-primary/20">
          <Loader2 className="size-3 animate-spin" />
          运行中
        </Badge>
      );
    case "ok":
      return (
        <Badge variant="outline" className="gap-1 border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300">
          <CheckCircle2 className="size-3" />
          已达标
        </Badge>
      );
    case "catching_up":
      return (
        <Badge variant="secondary" className="gap-1 text-amber-700 dark:text-amber-300">
          <RefreshCw className="size-3" />
          追赶中
        </Badge>
      );
    case "error":
      return (
        <Badge variant="destructive" className="gap-1">
          <XCircle className="size-3" />
          异常
        </Badge>
      );
    default:
      return <Badge variant="outline">{status}</Badge>;
  }
}

const FEISHU_EVENT_LABELS: Record<string, string> = {
  rebalance: "调仓提醒",
  task_failed: "自动更新失败告警",
  data_audit_alert: "每日数据体检告警",
};

function FeishuStatusBadge({ status }: { status: string }) {
  switch (status) {
    case "sent":
      return (
        <Badge variant="outline" className="gap-1 border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300">
          <CheckCircle2 className="size-3" />
          已发送
        </Badge>
      );
    case "sending":
      return (
        <Badge className="gap-1 bg-primary/15 text-primary border-primary/30 hover:bg-primary/20">
          <Loader2 className="size-3 animate-spin" />
          发送中
        </Badge>
      );
    case "pending":
      return (
        <Badge variant="secondary" className="gap-1">
          <Clock className="size-3" />
          待发送
        </Badge>
      );
    case "failed":
      return (
        <Badge variant="secondary" className="gap-1 text-amber-700 dark:text-amber-300">
          <AlertTriangle className="size-3" />
          重试中
        </Badge>
      );
    case "exhausted":
      return (
        <Badge variant="destructive" className="gap-1">
          <XCircle className="size-3" />
          已耗尽
        </Badge>
      );
    default:
      return <Badge variant="outline">{status}</Badge>;
  }
}

export function AdminTasksClient() {
  const router = useRouter();
  const { isSuperAdmin, ready } = useAuth();

  const [data, setData] = useState<AdminTasksResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const loadedRef = useRef(false);

  // 页内视图与筛选状态（均在早返回之前声明，严格遵守 Rules of Hooks）
  const [activeTab, setActiveTab] = useState<"tasks" | "etl" | "feishu">("tasks");
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [typeFilter, setTypeFilter] = useState<string>("all");
  const [searchInput, setSearchInput] = useState<string>("");
  const [debouncedQuery, setDebouncedQuery] = useState<string>("");
  const [offset, setOffset] = useState<number>(0);
  const [etlDatasetFilter, setEtlDatasetFilter] = useState<string>("all");

  // 自动轮询与实时耗时时钟（避免在 SSR/首屏同步 render 中调用 Date.now()）
  const [autoRefresh, setAutoRefresh] = useState<boolean>(true);
  const [nowMs, setNowMs] = useState<number | null>(null);

  // 操作按钮与详情弹窗
  const [syncBusy, setSyncBusy] = useState(false);
  const [enqueueBusy, setEnqueueBusy] = useState(false);
  const [recomputeBusy, setRecomputeBusy] = useState(false);
  const [replayBusyDataset, setReplayBusyDataset] = useState<string | null>(null);
  const [retryingKey, setRetryingKey] = useState<string | null>(null);
  const [selectedTask, setSelectedTask] = useState<AdminTaskItem | null>(null);

  // 搜索防抖，重置分页至第一页
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(searchInput.trim());
      setOffset(0);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  const load = useCallback(
    async (opts?: { silent?: boolean }) => {
      const useSilent = opts?.silent ?? loadedRef.current;
      if (useSilent) setRefreshing(true);
      else setLoading(true);
      try {
        const res = await api.listAdminTasks({
          status: statusFilter === "all" ? undefined : statusFilter,
          task_type: typeFilter === "all" ? undefined : typeFilter,
          q: debouncedQuery || undefined,
          limit: PAGE_SIZE,
          offset,
          etl_limit: 30,
        });
        setData(res);
        setError(null);
        loadedRef.current = true;
        // 若已打开某条任务的详情弹窗，同步更新弹窗内进度
        setSelectedTask((prev) => {
          if (!prev) return null;
          const updated = res.tasks.find((t) => t.task_id === prev.task_id);
          return updated ?? prev;
        });
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setRefreshing(false);
        setLoading(false);
      }
    },
    [statusFilter, typeFilter, debouncedQuery, offset],
  );

  // 权限门禁与初始加载
  useEffect(() => {
    if (!ready) return;
    if (!isSuperAdmin) {
      router.replace("/dashboard");
      return;
    }
    void load();
  }, [ready, isSuperAdmin, router, load]);

  const hasActiveWork = useMemo(() => {
    if (!data) return false;
    return data.summary.active > 0 || data.etl.running_count > 0;
  }, [data]);

  // 自适应轮询：存在活跃任务时 2s 轮询以实时推进进度条，空闲时 10s 轻量巡检；切后台标签页暂停
  useEffect(() => {
    if (!ready || !isSuperAdmin || !autoRefresh) return;
    const intervalMs = hasActiveWork ? 2000 : 10000;
    const id = window.setInterval(() => {
      if (document.visibilityState === "visible") {
        void load({ silent: true });
      }
    }, intervalMs);
    const onVisibility = () => {
      if (document.visibilityState === "visible") {
        void load({ silent: true });
      }
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [ready, isSuperAdmin, autoRefresh, hasActiveWork, load]);

  // 客户端挂载后维护秒级时钟，用于运行中/排队中任务的动态已耗时展示
  useEffect(() => {
    setNowMs(Date.now());
    if (!hasActiveWork) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [hasActiveWork]);

  const activeSpotlightTasks = useMemo(
    () => (data?.tasks ?? []).filter((t) => t.status === "running" || t.status === "queued").slice(0, 6),
    [data],
  );

  const etlReadyCount = useMemo(
    () => (data?.etl.datasets ?? []).filter((d) => d.ready).length,
    [data],
  );

  const filteredEtlRuns = useMemo(() => {
    const runs = data?.etl.runs ?? [];
    if (etlDatasetFilter === "all") return runs;
    return runs.filter((r) => r.dataset === etlDatasetFilter);
  }, [data, etlDatasetFilter]);

  const triggerSyncAll = async () => {
    setSyncBusy(true);
    try {
      const res = await api.syncAllAssets();
      toast.success(`已提交全量增量拉取任务（${res.task_id.slice(0, 8)}…）`);
      setActiveTab("tasks");
      await load({ silent: true });
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e));
    } finally {
      setSyncBusy(false);
    }
  };

  const triggerEnqueueReady = async () => {
    setEnqueueBusy(true);
    try {
      const res = await api.enqueueReadyPortfolios();
      toast.success(
        res.queued > 0
          ? `已排队 ${res.queued} 个就绪组合的 T-1 自动更新`
          : "当前所有组合均已是最新，无需排队",
      );
      setActiveTab("tasks");
      await load({ silent: true });
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e));
    } finally {
      setEnqueueBusy(false);
    }
  };

  const triggerRecomputeAll = async () => {
    setRecomputeBusy(true);
    try {
      const res = await api.recomputeAllPortfolios();
      toast.success(`已将 ${res.enqueued} 个组合加入回测队列`);
      setActiveTab("tasks");
      await load({ silent: true });
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e));
    } finally {
      setRecomputeBusy(false);
    }
  };

  const triggerReplayDataset = async (dataset: string) => {
    setReplayBusyDataset(dataset);
    try {
      const res = await api.replayEtlDataset(dataset);
      if (res.error) {
        toast.error(res.error.message || "触发波次重放失败");
      } else {
        toast.success(`已触发 ${datasetLabel(dataset)} 补拉波次`);
        window.setTimeout(() => void load({ silent: true }), 2500);
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e));
    } finally {
      setReplayBusyDataset(null);
    }
  };

  const triggerRetryNotification = async (notificationId: number) => {
    const key = `notif:${notificationId}`;
    setRetryingKey(key);
    try {
      await api.retryFeishuNotification(notificationId);
      toast.success(`已重新派发飞书通知 #${notificationId}`);
      window.setTimeout(() => void load({ silent: true }), 1500);
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e));
    } finally {
      setRetryingKey(null);
    }
  };

  const triggerRetryCommand = async (commandEventId: number) => {
    const key = `cmd:${commandEventId}`;
    setRetryingKey(key);
    try {
      await api.retryFeishuCommand(commandEventId);
      toast.success(`已重新派发飞书命令回复 #${commandEventId}`);
      window.setTimeout(() => void load({ silent: true }), 1500);
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e));
    } finally {
      setRetryingKey(null);
    }
  };

  const copyText = async (value: string, label: string) => {
    try {
      await navigator.clipboard.writeText(value);
      toast.success(`已复制${label}`);
    } catch {
      toast.error("无法访问剪贴板，请手动选择复制");
    }
  };

  const resetFilters = () => {
    setStatusFilter("all");
    setTypeFilter("all");
    setSearchInput("");
    setDebouncedQuery("");
    setOffset(0);
  };

  if (!ready || !isSuperAdmin) {
    return (
      <LoadingRegion label="正在加载后台任务监控" className="w-full flex-1">
        <div className="mx-auto w-full max-w-[1600px] space-y-6 p-6">
          <PageHeaderSkeleton withActions className="border-b-0 pb-0" />
          <StatCardsSkeleton count={4} columns="grid-cols-2 lg:grid-cols-4" />
          <div className="overflow-hidden rounded-xl border border-border bg-card">
            <TableSkeleton rows={6} columns={7} firstColWidth="w-28" />
          </div>
        </div>
      </LoadingRegion>
    );
  }

  const summary = data?.summary ?? {
    queued: 0,
    running: 0,
    active: 0,
    success_24h: 0,
    failed_24h: 0,
    total: 0,
    active_by_type: {},
  };
  const tasks = data?.tasks ?? [];
  const filteredTotal = data?.filtered_total ?? 0;
  const etl = data?.etl;
  const feishu = data?.feishu;
  const feishuAttentionCount = feishu?.available
    ? (feishu.outbox_summary.failed +
        feishu.outbox_summary.exhausted +
        feishu.outbox_summary.pending +
        feishu.command_summary.failed +
        feishu.command_summary.exhausted +
        feishu.command_summary.pending)
    : 0;
  const hasFilters = statusFilter !== "all" || typeFilter !== "all" || debouncedQuery !== "";
  const pageStart = filteredTotal === 0 ? 0 : offset + 1;
  const pageEnd = Math.min(offset + tasks.length, filteredTotal);

  return (
    <div className="mx-auto w-full max-w-[1600px] flex-1 space-y-6 p-6">
      {/* 顶部标题与全局操作栏 */}
      <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="text-2xl font-semibold tracking-tight">后台任务</h1>
            {data?.task_mode && (
              <Badge variant="outline" className="font-mono text-xs">
                {data.task_mode === "inline" ? "Inline 本地任务" : "Celery 队列"}
              </Badge>
            )}
            {hasActiveWork && (
              <Badge className="gap-1.5 bg-primary/15 text-primary border-primary/30 hover:bg-primary/20">
                <span className="size-1.5 rounded-full bg-primary animate-pulse" />
                实时同步中（2s）
              </Badge>
            )}
            {refreshing && (
              <Loader2 className="size-3.5 animate-spin text-muted-foreground" aria-label="正在刷新" />
            )}
          </div>
          <p className="text-sm text-muted-foreground">
            统一监控组合回测、T-1 自动日更、全量/单标的行情拉取、场外衍生品定价及统一行情 ETL 波次运行进度。
            {data?.generated_at ? ` · 最近同步 ${formatTimeOnly(data.generated_at)}` : ""}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <label className="mr-1 inline-flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-1.5 text-xs text-muted-foreground">
            <Switch
              checked={autoRefresh}
              onCheckedChange={setAutoRefresh}
              aria-label="自动刷新任务进度"
            />
            <span>自动刷新</span>
          </label>

          <Button
            variant="outline"
            size="sm"
            onClick={() => void load({ silent: true })}
            disabled={loading || refreshing}
          >
            <RefreshCw className={`mr-1.5 size-3.5 ${refreshing ? "animate-spin" : ""}`} />
            刷新
          </Button>

          <Button
            variant="outline"
            size="sm"
            onClick={() => void triggerSyncAll()}
            disabled={syncBusy}
          >
            {syncBusy ? (
              <Loader2 className="mr-1.5 size-3.5 animate-spin" />
            ) : (
              <Download className="mr-1.5 size-3.5" />
            )}
            拉取增量行情
          </Button>

          <Button
            variant="outline"
            size="sm"
            onClick={() => void triggerEnqueueReady()}
            disabled={enqueueBusy}
          >
            {enqueueBusy ? (
              <Loader2 className="mr-1.5 size-3.5 animate-spin" />
            ) : (
              <Play className="mr-1.5 size-3.5" />
            )}
            排队就绪组合
          </Button>

          <AlertDialog>
            <AlertDialogTrigger asChild>
              <Button variant="outline" size="sm" disabled={recomputeBusy}>
                {recomputeBusy ? (
                  <Loader2 className="mr-1.5 size-3.5 animate-spin" />
                ) : (
                  <RotateCcw className="mr-1.5 size-3.5" />
                )}
                重算全部组合
              </Button>
            </AlertDialogTrigger>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>确认强制重算全部组合？</AlertDialogTitle>
                <AlertDialogDescription>
                  将把所有非运行中且包含有效成分的组合（含示例组合）逐一加入回测队列。组合数量较多时会持续占用计算进程，您可在本页实时观察每个组合的进度。
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel>取消</AlertDialogCancel>
                <AlertDialogAction onClick={() => void triggerRecomputeAll()}>
                  确认全部重算
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>

          <Button asChild variant="outline" size="sm">
            <Link href="/admin/market-data">
              <Activity className="mr-1.5 size-3.5" />
              数据健康
            </Link>
          </Button>
        </div>
      </div>

      {error && (
        <div
          role="alert"
          className="flex items-center justify-between gap-3 rounded-lg border border-destructive/30 bg-destructive/10 p-4 text-sm text-destructive"
        >
          <span>加载任务状态失败：{error}</span>
          <Button variant="outline" size="sm" onClick={() => void load()}>
            重试
          </Button>
        </div>
      )}

      {/* 核心概览指标卡 */}
      {loading && !data ? (
        <StatCardsSkeleton count={4} columns="grid-cols-2 lg:grid-cols-4" cardHeight="h-[104px]" />
      ) : (
        <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
          <button
            type="button"
            onClick={() => {
              setActiveTab("tasks");
              setStatusFilter((prev) => (prev === "active" ? "all" : "active"));
              setOffset(0);
            }}
            className={`rounded-xl border bg-card p-4 text-left transition-colors hover:border-primary/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:p-5 ${
              statusFilter === "active" && activeTab === "tasks"
                ? "border-primary ring-1 ring-primary/30"
                : summary.active > 0
                  ? "border-primary/40"
                  : "border-border"
            }`}
          >
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>进行中任务</span>
              <ListChecks className="size-4 text-primary" />
            </div>
            <div className="mt-2 flex items-baseline gap-2">
              <span className="font-mono text-2xl font-semibold">{summary.active}</span>
              <span className="text-xs text-muted-foreground">
                {summary.running} 执行 · {summary.queued} 排队
              </span>
            </div>
            <div className="mt-1.5 truncate text-xs text-muted-foreground">
              {Object.keys(summary.active_by_type).length > 0
                ? Object.entries(summary.active_by_type)
                    .map(([k, n]) => `${taskTypeLabel(k)} ×${n}`)
                    .join(" · ")
                : "当前队列空闲"}
            </div>
          </button>

          <button
            type="button"
            onClick={() => {
              setActiveTab("tasks");
              setStatusFilter((prev) => (prev === "success" ? "all" : "success"));
              setOffset(0);
            }}
            className={`rounded-xl border bg-card p-4 text-left transition-colors hover:border-primary/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:p-5 ${
              statusFilter === "success" && activeTab === "tasks"
                ? "border-primary ring-1 ring-primary/30"
                : "border-border"
            }`}
          >
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>近 24 小时完成</span>
              <CheckCircle2 className="size-4 text-emerald-600 dark:text-emerald-400" />
            </div>
            <div className="mt-2 flex items-baseline gap-2">
              <span className="font-mono text-2xl font-semibold text-emerald-700 dark:text-emerald-300">
                {summary.success_24h}
              </span>
              <span className="text-xs text-muted-foreground">已完成</span>
            </div>
            <div className="mt-1.5 text-xs text-muted-foreground">
              历史累计记录 {summary.total} 条
            </div>
          </button>

          <button
            type="button"
            onClick={() => {
              setActiveTab("tasks");
              setStatusFilter((prev) => (prev === "failed" ? "all" : "failed"));
              setOffset(0);
            }}
            className={`rounded-xl border bg-card p-4 text-left transition-colors hover:border-primary/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:p-5 ${
              statusFilter === "failed" && activeTab === "tasks"
                ? "border-destructive ring-1 ring-destructive/30"
                : summary.failed_24h > 0
                  ? "border-destructive/40"
                  : "border-border"
            }`}
          >
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>近 24 小时失败</span>
              <AlertTriangle
                className={`size-4 ${summary.failed_24h > 0 ? "text-destructive" : "text-muted-foreground"}`}
              />
            </div>
            <div className="mt-2 flex items-baseline gap-2">
              <span
                className={`font-mono text-2xl font-semibold ${
                  summary.failed_24h > 0 ? "text-destructive" : ""
                }`}
              >
                {summary.failed_24h}
              </span>
              <span className="text-xs text-muted-foreground">异常终止</span>
            </div>
            <div className="mt-1.5 text-xs text-muted-foreground">
              {summary.failed_24h > 0 ? "点击筛选查看失败原因" : "近 24 小时无失败任务"}
            </div>
          </button>

          <button
            type="button"
            onClick={() => setActiveTab("etl")}
            className={`rounded-xl border bg-card p-4 text-left transition-colors hover:border-primary/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:p-5 ${
              activeTab === "etl" ? "border-primary ring-1 ring-primary/30" : "border-border"
            }`}
          >
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>行情 ETL 波次状态</span>
              <Database className="size-4 text-primary" />
            </div>
            <div className="mt-2 flex items-baseline gap-2">
              <span className="font-mono text-2xl font-semibold">
                {etl?.available ? `${etlReadyCount}/${etl.datasets.length}` : "—"}
              </span>
              <span className="text-xs text-muted-foreground">
                {etl?.available ? "数据集已追平" : "未启用"}
              </span>
            </div>
            <div className="mt-1.5 truncate text-xs text-muted-foreground">
              {etl?.available
                ? `运行波次 ${etl.running_count} · 待追赶 ${etl.backlog_total}`
                : "点击查看统一行情 ETL 状态"}
            </div>
          </button>
        </div>
      )}

      {/* 活跃任务实时进度看板（当有 running / queued 任务时自动浮现） */}
      {activeSpotlightTasks.length > 0 && (
        <Card className="border-primary/30 bg-primary/[0.02]">
          <CardHeader className="pb-3">
            <div className="flex items-center justify-between gap-2">
              <CardTitle className="flex items-center gap-2 text-base">
                <Loader2 className="size-4 animate-spin text-primary" />
                正在执行的后台任务（{summary.active}）
              </CardTitle>
              <span className="text-xs text-muted-foreground">每 2 秒自动同步进度</span>
            </div>
          </CardHeader>
          <CardContent className="grid gap-3 pt-0 sm:pt-0 md:grid-cols-2 xl:grid-cols-3">
            {activeSpotlightTasks.map((task) => (
              <div
                key={task.task_id}
                className="flex flex-col justify-between gap-2.5 rounded-lg border border-border bg-card p-3.5 shadow-xs"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <TaskStatusBadge status={task.status} />
                      <Badge variant="outline" className="text-xs font-normal">
                        {taskTypeLabel(task.task_type)}
                      </Badge>
                      {task.initiated_via === "mcp" && (
                        <Badge variant="secondary" className="font-mono text-[11px]">
                          MCP
                        </Badge>
                      )}
                    </div>
                    <div className="mt-1.5 truncate text-sm font-medium">
                      {task.portfolio_name
                        ? `${task.portfolio_name} (#${task.portfolio_id})`
                        : task.owner_email || `任务 ${task.task_id.slice(0, 8)}`}
                    </div>
                  </div>
                  <span className="shrink-0 font-mono text-xs text-muted-foreground">
                    {computeLiveDuration(task, nowMs)}
                  </span>
                </div>

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="truncate text-muted-foreground">
                      {task.progress_message || (task.status === "queued" ? "等待 worker 认领…" : "执行中…")}
                    </span>
                    <span className="shrink-0 font-mono font-medium">
                      {task.progress_pct}%
                      {task.progress_total > 1 ? ` (${task.progress_current}/${task.progress_total})` : ""}
                    </span>
                  </div>
                  <Progress value={task.progress_pct} className="h-2" />
                </div>
              </div>
            ))}
          </CardContent>
        </Card>
      )}

      {/* 主体三 Tab：异步任务队列 vs 行情 ETL 波次 vs 飞书通知与命令队列 */}
      <Tabs value={activeTab} onValueChange={(v) => setActiveTab(v as "tasks" | "etl" | "feishu")} className="space-y-4">
        <TabsList>
          <TabsTrigger value="tasks" className="gap-2">
            异步计算与同步任务
            {summary.active > 0 && (
              <Badge variant="secondary" className="h-5 px-1.5 font-mono text-xs">
                {summary.active}
              </Badge>
            )}
          </TabsTrigger>
          <TabsTrigger value="etl" className="gap-2">
            行情 ETL 波次进度
            {etl?.available && (etl.running_count > 0 || etl.catching_up_count > 0) && (
              <Badge variant="secondary" className="h-5 px-1.5 font-mono text-xs">
                {etl.running_count > 0 ? `${etl.running_count} 运行` : `${etl.catching_up_count} 追赶`}
              </Badge>
            )}
          </TabsTrigger>
          <TabsTrigger value="feishu" className="gap-2">
            飞书通知与命令队列
            {feishuAttentionCount > 0 && (
              <Badge variant="destructive" className="h-5 px-1.5 font-mono text-xs">
                {feishuAttentionCount}
              </Badge>
            )}
          </TabsTrigger>
        </TabsList>

        {/* Tab 1: bp_task 异步任务列表 */}
        <TabsContent value="tasks" className="mt-0 space-y-4">
          <Card>
            <CardHeader>
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <div>
                  <CardTitle className="text-base">任务执行记录</CardTitle>
                  <CardDescription>
                    执行中与排队中的任务固定置顶显示；点击「详情」可查看完整耗时、执行节点、报错栈或结果摘要。
                  </CardDescription>
                </div>
                <span className="text-xs text-muted-foreground">
                  {filteredTotal > 0 ? `显示第 ${pageStart}–${pageEnd} 条 / 共 ${filteredTotal} 条` : "共 0 条"}
                </span>
              </div>

              <div className="flex flex-wrap items-center gap-2 pt-2">
                <div className="relative min-w-[220px] flex-1">
                  <Search className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
                  <Input
                    placeholder="搜索任务 ID / 组合名称 / 发起邮箱 / 进度与报错信息"
                    value={searchInput}
                    onChange={(e) => setSearchInput(e.target.value)}
                    className="pl-8"
                  />
                </div>

                <Select
                  value={statusFilter}
                  onValueChange={(v) => {
                    setStatusFilter(v);
                    setOffset(0);
                  }}
                >
                  <SelectTrigger className="w-[155px]" aria-label="按任务状态筛选">
                    <SelectValue placeholder="全部状态" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="all">全部状态</SelectItem>
                    <SelectItem value="active">进行中 (排队+执行)</SelectItem>
                    <SelectItem value="running">执行中</SelectItem>
                    <SelectItem value="queued">排队中</SelectItem>
                    <SelectItem value="success">已完成</SelectItem>
                    <SelectItem value="failed">失败</SelectItem>
                    <SelectItem value="cancelled">已取消</SelectItem>
                  </SelectContent>
                </Select>

                <Select
                  value={typeFilter}
                  onValueChange={(v) => {
                    setTypeFilter(v);
                    setOffset(0);
                  }}
                >
                  <SelectTrigger className="w-[165px]" aria-label="按任务类型筛选">
                    <SelectValue placeholder="全部类型" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="all">全部任务类型</SelectItem>
                    <SelectItem value="backtest">组合回测</SelectItem>
                    <SelectItem value="daily_update">自动日更</SelectItem>
                    <SelectItem value="ingest_all">全量行情拉取</SelectItem>
                    <SelectItem value="asset_ingest">单标的补拉</SelectItem>
                    <SelectItem value="otc_price">场外衍生品定价</SelectItem>
                    <SelectItem value="ingest">行情拉取</SelectItem>
                    <SelectItem value="clean">行情清洗</SelectItem>
                  </SelectContent>
                </Select>

                {hasFilters && (
                  <Button variant="ghost" size="sm" onClick={resetFilters}>
                    重置筛选
                  </Button>
                )}
              </div>
            </CardHeader>

            <CardContent className="overflow-x-auto pt-0 sm:pt-0">
              {loading && !data ? (
                <TableSkeleton rows={6} columns={7} firstColWidth="w-28" />
              ) : tasks.length === 0 ? (
                <EmptyState
                  icon={ListChecks}
                  title={hasFilters ? "没有符合当前筛选条件的任务" : "暂无后台任务记录"}
                  description={
                    hasFilters
                      ? "可尝试清除状态、类型或关键词筛选查看全部历史任务。"
                      : "当触发组合回测、自动日更、行情增量拉取或场外衍生品定价时，任务实时进度将在此展示。"
                  }
                  action={
                    hasFilters ? (
                      <Button variant="outline" size="sm" onClick={resetFilters}>
                        清除筛选条件
                      </Button>
                    ) : undefined
                  }
                />
              ) : (
                <>
                  <Table className="min-w-[1080px]">
                    <TableHeader>
                      <TableRow>
                        <TableHead className="w-[110px] whitespace-nowrap">状态</TableHead>
                        <TableHead className="w-[150px] whitespace-nowrap">任务类型</TableHead>
                        <TableHead className="min-w-[190px]">关联对象 / 发起人</TableHead>
                        <TableHead className="min-w-[290px]">实时进度与阶段说明</TableHead>
                        <TableHead className="whitespace-nowrap">创建时间</TableHead>
                        <TableHead className="whitespace-nowrap">耗时</TableHead>
                        <TableHead className="text-right whitespace-nowrap">操作</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {tasks.map((task) => {
                        const isFailed = task.status === "failed";
                        return (
                          <TableRow key={task.task_id}>
                            <TableCell className="whitespace-nowrap">
                              <TaskStatusBadge status={task.status} />
                            </TableCell>

                            <TableCell className="whitespace-nowrap">
                              <div className="flex flex-wrap items-center gap-1.5">
                                <span className="text-sm font-medium">{taskTypeLabel(task.task_type)}</span>
                                {task.initiated_via === "mcp" && (
                                  <Badge variant="secondary" className="font-mono text-[11px]">
                                    MCP
                                  </Badge>
                                )}
                              </div>
                              <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                                {task.task_id.slice(0, 8)}
                              </div>
                            </TableCell>

                            <TableCell>
                              <div className="space-y-0.5">
                                {task.portfolio_id != null ? (
                                  <div className="flex items-center gap-1.5">
                                    <Link
                                      href={`/dashboard?id=${task.portfolio_id}`}
                                      className="font-medium text-foreground underline-offset-4 hover:underline"
                                    >
                                      {task.portfolio_name || `组合 #${task.portfolio_id}`}
                                    </Link>
                                    {task.portfolio_is_demo && (
                                      <Badge variant="outline" className="h-4 px-1 text-[10px]">
                                        示例
                                      </Badge>
                                    )}
                                  </div>
                                ) : (
                                  <span className="text-sm text-muted-foreground">
                                    {task.task_type === "otc_price" ? "场外衍生品定价" : "系统全局任务"}
                                  </span>
                                )}
                                <div className="text-xs text-muted-foreground">
                                  {task.owner_email || "系统自动调度"}
                                </div>
                              </div>
                            </TableCell>

                            <TableCell className="max-w-[360px]">
                              <div className="space-y-1.5">
                                <div className="flex items-center justify-between gap-2 text-xs">
                                  <span
                                    className={`truncate ${
                                      isFailed ? "font-medium text-destructive" : "text-muted-foreground"
                                    }`}
                                    title={task.error || task.progress_message || undefined}
                                  >
                                    {isFailed
                                      ? task.error || task.progress_message || "执行失败"
                                      : task.progress_message || "—"}
                                  </span>
                                  <span className="shrink-0 font-mono text-muted-foreground">
                                    {task.progress_pct}%
                                    {task.progress_total > 1
                                      ? ` (${task.progress_current}/${task.progress_total})`
                                      : ""}
                                  </span>
                                </div>
                                <Progress
                                  value={task.progress_pct}
                                  className={`h-1.5 ${isFailed ? "bg-destructive/20 [&>[data-slot=progress-indicator]]:bg-destructive" : ""}`}
                                />
                              </div>
                            </TableCell>

                            <TableCell className="whitespace-nowrap font-mono text-xs text-muted-foreground">
                              {formatDateTime(task.created_at)}
                            </TableCell>

                            <TableCell className="whitespace-nowrap font-mono text-xs">
                              {computeLiveDuration(task, nowMs)}
                            </TableCell>

                            <TableCell className="text-right whitespace-nowrap">
                              <div className="inline-flex items-center gap-1.5">
                                {task.portfolio_id != null && (
                                  <Button asChild variant="ghost" size="sm" className="h-8 px-2">
                                    <Link href={`/dashboard?id=${task.portfolio_id}`} title="前往组合回测看板">
                                      <ExternalLink className="size-3.5" />
                                      <span className="sr-only">查看组合</span>
                                    </Link>
                                  </Button>
                                )}
                                <Button
                                  variant="outline"
                                  size="sm"
                                  className="h-8"
                                  onClick={() => setSelectedTask(task)}
                                >
                                  <Eye className="mr-1 size-3.5" />
                                  详情
                                </Button>
                              </div>
                            </TableCell>
                          </TableRow>
                        );
                      })}
                    </TableBody>
                  </Table>

                  {filteredTotal > PAGE_SIZE && (
                    <div className="mt-4 flex items-center justify-between border-t border-border pt-4 text-xs text-muted-foreground">
                      <span>
                        第 {Math.floor(offset / PAGE_SIZE) + 1} / {Math.ceil(filteredTotal / PAGE_SIZE)} 页
                      </span>
                      <div className="flex items-center gap-2">
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={offset === 0}
                          onClick={() => setOffset((prev) => Math.max(0, prev - PAGE_SIZE))}
                        >
                          <ChevronLeft className="mr-1 size-3.5" />
                          上一页
                        </Button>
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={offset + PAGE_SIZE >= filteredTotal}
                          onClick={() => setOffset((prev) => prev + PAGE_SIZE)}
                        >
                          下一页
                          <ChevronRight className="ml-1 size-3.5" />
                        </Button>
                      </div>
                    </div>
                  )}
                </>
              )}
            </CardContent>
          </Card>
        </TabsContent>

        {/* Tab 2: 行情 ETL 波次进度 */}
        <TabsContent value="etl" className="mt-0 space-y-4">
          {!etl?.available ? (
            <EmptyState
              icon={Database}
              title="当前数据库尚未启用统一行情 ETL 运行表"
              description="应用 ddl/75_etl_health.sql 并启动 bp-etl 服务后，可在此实时查看四大数据集覆盖率进度与波次运行记录。"
            />
          ) : (
            <>
              <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
                {etl.datasets.map((ds: AdminEtlDatasetItem) => {
                  const covPct =
                    ds.coverage && ds.coverage.total > 0
                      ? Math.min(100, Math.round((ds.coverage.covered / ds.coverage.total) * 10000) / 100)
                      : ds.last_run?.achieved_coverage != null
                        ? Math.min(100, Math.round(ds.last_run.achieved_coverage * 10000) / 100)
                        : 0;
                  return (
                    <Card key={ds.dataset} className={ds.ready ? "" : "border-amber-500/40"}>
                      <CardHeader className="pb-2">
                        <CardTitle className="flex items-center justify-between text-base">
                          <span>{datasetLabel(ds.dataset)}</span>
                          {ds.ready ? (
                            <Badge
                              variant="outline"
                              className="border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                            >
                              已追平
                            </Badge>
                          ) : (
                            <Badge variant="secondary" className="text-amber-700 dark:text-amber-300">
                              待追赶
                            </Badge>
                          )}
                        </CardTitle>
                        <CardDescription>
                          最新追平日：{ds.last_success_date ?? "—"}（基准日 {ds.latest_trading_date ?? "—"}）
                        </CardDescription>
                      </CardHeader>
                      <CardContent className="space-y-3 pt-0 text-xs sm:pt-0">
                        <div className="space-y-1.5">
                          <div className="flex items-center justify-between">
                            <span className="text-muted-foreground">当日覆盖进度</span>
                            <span className="font-mono font-medium">
                              {ds.coverage
                                ? `${ds.coverage.covered}/${ds.coverage.total} (${covPct.toFixed(2)}%)`
                                : `${covPct.toFixed(2)}%`}
                            </span>
                          </div>
                          <Progress value={covPct} className="h-2" />
                        </div>

                        <div className="flex items-center justify-between text-muted-foreground">
                          <span>待追赶队列：{ds.backlog} 条</span>
                          <span>
                            {ds.last_run ? `波次 #${ds.last_run.run_id} (${ds.last_run.status})` : "暂无波次"}
                          </span>
                        </div>

                        <div className="pt-1">
                          <Button
                            variant="outline"
                            size="sm"
                            className="w-full"
                            disabled={replayBusyDataset === ds.dataset}
                            onClick={() => void triggerReplayDataset(ds.dataset)}
                          >
                            {replayBusyDataset === ds.dataset ? (
                              <Loader2 className="mr-1.5 size-3.5 animate-spin" />
                            ) : (
                              <RefreshCw className="mr-1.5 size-3.5" />
                            )}
                            手动重放一波次
                          </Button>
                        </div>
                      </CardContent>
                    </Card>
                  );
                })}
              </div>

              <Card>
                <CardHeader>
                  <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                    <div>
                      <CardTitle className="text-base">最近 ETL 波次运行记录</CardTitle>
                      <CardDescription>
                        展示最新 30 个波次的覆盖率推进与落库行数；`追赶中` 表示波次完成后继续在下一轮补齐剩余标的。
                      </CardDescription>
                    </div>
                    <Select value={etlDatasetFilter} onValueChange={setEtlDatasetFilter}>
                      <SelectTrigger className="w-[180px]" aria-label="筛选 ETL 数据集">
                        <SelectValue placeholder="全部数据集" />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="all">全部数据集</SelectItem>
                        <SelectItem value="a_stock">A 股个股</SelectItem>
                        <SelectItem value="hk_stock">港股个股</SelectItem>
                        <SelectItem value="etf">场内基金（ETF/LOF）</SelectItem>
                        <SelectItem value="fund_nav">场外基金净值</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                </CardHeader>
                <CardContent className="overflow-x-auto pt-0 sm:pt-0">
                  {filteredEtlRuns.length === 0 ? (
                    <EmptyState
                      compact
                      icon={Database}
                      title="暂无 ETL 波次记录"
                      description="尚未记录到符合当前数据集筛选的波次运行。"
                    />
                  ) : (
                    <Table className="min-w-[920px]">
                      <TableHeader>
                        <TableRow>
                          <TableHead className="whitespace-nowrap">波次 ID</TableHead>
                          <TableHead className="whitespace-nowrap">数据集</TableHead>
                          <TableHead className="whitespace-nowrap">目标交易日</TableHead>
                          <TableHead className="whitespace-nowrap">Wave</TableHead>
                          <TableHead className="whitespace-nowrap">状态</TableHead>
                          <TableHead className="min-w-[220px]">覆盖率进度（实际 / 目标）</TableHead>
                          <TableHead className="whitespace-nowrap">写入行数</TableHead>
                          <TableHead className="whitespace-nowrap">错误数</TableHead>
                          <TableHead className="whitespace-nowrap">开始时间</TableHead>
                          <TableHead className="whitespace-nowrap">耗时</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {filteredEtlRuns.map((run: AdminEtlRunItem) => {
                          const achievedPct =
                            run.achieved_coverage != null ? Math.min(100, run.achieved_coverage * 100) : 0;
                          const targetPct =
                            run.target_coverage != null ? (run.target_coverage * 100).toFixed(1) : null;
                          return (
                            <TableRow key={run.run_id}>
                              <TableCell className="font-mono text-xs">#{run.run_id}</TableCell>
                              <TableCell className="font-medium">{datasetLabel(run.dataset)}</TableCell>
                              <TableCell className="font-mono text-xs">{run.trade_date ?? "—"}</TableCell>
                              <TableCell className="font-mono text-xs">{run.wave}</TableCell>
                              <TableCell>
                                <EtlStatusBadge status={run.status} />
                              </TableCell>
                              <TableCell>
                                <div className="space-y-1">
                                  <div className="flex items-center justify-between font-mono text-xs">
                                    <span>
                                      {run.achieved_coverage != null
                                        ? `${(run.achieved_coverage * 100).toFixed(2)}%`
                                        : "—"}
                                    </span>
                                    {targetPct && (
                                      <span className="text-muted-foreground">目标 {targetPct}%</span>
                                    )}
                                  </div>
                                  <Progress value={achievedPct} className="h-1.5" />
                                </div>
                              </TableCell>
                              <TableCell className="font-mono text-xs">{run.rows_written}</TableCell>
                              <TableCell
                                className={`font-mono text-xs ${
                                  run.errors > 0 ? "font-medium text-destructive" : "text-muted-foreground"
                                }`}
                              >
                                {run.errors}
                              </TableCell>
                              <TableCell className="whitespace-nowrap font-mono text-xs text-muted-foreground">
                                {formatDateTime(run.started_at)}
                              </TableCell>
                              <TableCell className="whitespace-nowrap font-mono text-xs">
                                {run.duration_ms != null
                                  ? formatDurationMs(run.duration_ms)
                                  : run.status === "running" && run.started_at && nowMs != null
                                    ? formatDurationMs(Math.max(0, nowMs - new Date(run.started_at).getTime()))
                                    : "—"}
                              </TableCell>
                            </TableRow>
                          );
                        })}
                      </TableBody>
                    </Table>
                  )}
                </CardContent>
              </Card>
            </>
          )}
        </TabsContent>

        {/* Tab 3: 飞书通知发件箱与命令队列 */}
        <TabsContent value="feishu" className="mt-0 space-y-4">
          {!feishu?.available ? (
            <EmptyState
              icon={MessageSquare}
              title="当前数据库尚未启用飞书通知与命令队列表"
              description="应用 ddl/33_feishu_notifications_and_commands.sql（或完整 schema.sql）后，可在此监控发件箱与机器人命令回复状态并一键重推。"
            />
          ) : (
            <div className="space-y-4">
              <Card>
                <CardHeader>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <CardTitle className="flex items-center gap-2 text-base">
                        <Send className="size-4 text-primary" />
                        飞书通知发件箱（bp_notification_outbox）
                      </CardTitle>
                      <CardDescription>
                        调仓提醒与自动更新失败告警的持久化发件箱；失败或已耗尽的记录支持手动重推。
                      </CardDescription>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 text-xs">
                      <Badge variant="outline">已发送 {feishu.outbox_summary.sent}</Badge>
                      <Badge variant="secondary">待发 {feishu.outbox_summary.pending + feishu.outbox_summary.sending}</Badge>
                      <Badge variant={feishu.outbox_summary.failed + feishu.outbox_summary.exhausted > 0 ? "destructive" : "outline"}>
                        失败/耗尽 {feishu.outbox_summary.failed + feishu.outbox_summary.exhausted}
                      </Badge>
                    </div>
                  </div>
                </CardHeader>
                <CardContent className="overflow-x-auto pt-0 sm:pt-0">
                  {feishu.notifications.length === 0 ? (
                    <EmptyState compact icon={Send} title="暂无飞书通知记录" description="组合自动日更触发调仓或失败告警时将在此展示。" />
                  ) : (
                    <Table className="min-w-[960px]">
                      <TableHeader>
                        <TableRow>
                          <TableHead className="whitespace-nowrap">ID</TableHead>
                          <TableHead className="whitespace-nowrap">状态</TableHead>
                          <TableHead className="whitespace-nowrap">事件类型</TableHead>
                          <TableHead className="min-w-[160px]">关联组合</TableHead>
                          <TableHead className="whitespace-nowrap">交易日</TableHead>
                          <TableHead className="whitespace-nowrap">尝试次数</TableHead>
                          <TableHead className="min-w-[220px]">最近错误</TableHead>
                          <TableHead className="whitespace-nowrap">时间</TableHead>
                          <TableHead className="text-right whitespace-nowrap">操作</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {feishu.notifications.map((item: AdminFeishuNotificationItem) => {
                          const key = `notif:${item.notification_id}`;
                          const canRetry = item.status !== "sent";
                          return (
                            <TableRow key={item.notification_id}>
                              <TableCell className="font-mono text-xs">#{item.notification_id}</TableCell>
                              <TableCell className="whitespace-nowrap">
                                <FeishuStatusBadge status={item.status} />
                              </TableCell>
                              <TableCell className="whitespace-nowrap text-sm">
                                {FEISHU_EVENT_LABELS[item.event_type] ?? item.event_type}
                              </TableCell>
                              <TableCell>
                                {item.portfolio_id != null ? (
                                  <Link
                                    href={`/dashboard?id=${item.portfolio_id}`}
                                    className="font-medium underline-offset-4 hover:underline"
                                  >
                                    {item.portfolio_name || `组合 #${item.portfolio_id}`}
                                  </Link>
                                ) : (
                                  "—"
                                )}
                              </TableCell>
                              <TableCell className="font-mono text-xs">{item.trade_date ?? "—"}</TableCell>
                              <TableCell className="font-mono text-xs">{item.attempts}</TableCell>
                              <TableCell className="max-w-[300px] truncate text-xs text-destructive" title={item.last_error || undefined}>
                                {item.last_error || "—"}
                              </TableCell>
                              <TableCell className="whitespace-nowrap font-mono text-xs text-muted-foreground">
                                {formatDateTime(item.sent_at || item.created_at)}
                              </TableCell>
                              <TableCell className="text-right whitespace-nowrap">
                                {canRetry ? (
                                  <Button
                                    variant="outline"
                                    size="sm"
                                    className="h-7 text-xs"
                                    disabled={retryingKey === key}
                                    onClick={() => void triggerRetryNotification(item.notification_id)}
                                  >
                                    {retryingKey === key ? (
                                      <Loader2 className="mr-1 size-3 animate-spin" />
                                    ) : (
                                      <RotateCcw className="mr-1 size-3" />
                                    )}
                                    重推
                                  </Button>
                                ) : (
                                  <span className="text-xs text-muted-foreground">—</span>
                                )}
                              </TableCell>
                            </TableRow>
                          );
                        })}
                      </TableBody>
                    </Table>
                  )}
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <CardTitle className="flex items-center gap-2 text-base">
                        <MessageSquare className="size-4 text-primary" />
                        飞书机器人命令队列（bp_feishu_command_event）
                      </CardTitle>
                      <CardDescription>
                        展示 `/position` 与 `/valuation` 入站指令的异步回复状态；回复失败可一键重试。
                      </CardDescription>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 text-xs">
                      <Badge variant="outline">已回复 {feishu.command_summary.sent}</Badge>
                      <Badge variant="secondary">待处理 {feishu.command_summary.pending + feishu.command_summary.sending}</Badge>
                      <Badge variant={feishu.command_summary.failed + feishu.command_summary.exhausted > 0 ? "destructive" : "outline"}>
                        失败/耗尽 {feishu.command_summary.failed + feishu.command_summary.exhausted}
                      </Badge>
                    </div>
                  </div>
                </CardHeader>
                <CardContent className="overflow-x-auto pt-0 sm:pt-0">
                  {feishu.commands.length === 0 ? (
                    <EmptyState compact icon={MessageSquare} title="暂无飞书命令记录" description="在群聊或私聊触发 /position、/valuation 时将在此展示。" />
                  ) : (
                    <Table className="min-w-[920px]">
                      <TableHeader>
                        <TableRow>
                          <TableHead className="whitespace-nowrap">ID</TableHead>
                          <TableHead className="whitespace-nowrap">状态</TableHead>
                          <TableHead className="whitespace-nowrap">命令</TableHead>
                          <TableHead className="min-w-[140px]">参数</TableHead>
                          <TableHead className="whitespace-nowrap">会话</TableHead>
                          <TableHead className="whitespace-nowrap">尝试次数</TableHead>
                          <TableHead className="min-w-[220px]">最近错误</TableHead>
                          <TableHead className="whitespace-nowrap">时间</TableHead>
                          <TableHead className="text-right whitespace-nowrap">操作</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {feishu.commands.map((item: AdminFeishuCommandItem) => {
                          const key = `cmd:${item.command_event_id}`;
                          const canRetry = item.status !== "sent";
                          return (
                            <TableRow key={item.command_event_id}>
                              <TableCell className="font-mono text-xs">#{item.command_event_id}</TableCell>
                              <TableCell className="whitespace-nowrap">
                                <FeishuStatusBadge status={item.status} />
                              </TableCell>
                              <TableCell className="font-mono text-xs font-medium">/{item.command}</TableCell>
                              <TableCell className="max-w-[200px] truncate text-xs">{item.argument || "（默认）"}</TableCell>
                              <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                                {item.chat_type === "group" ? "群聊" : item.chat_type === "p2p" ? "私聊" : item.chat_type}
                              </TableCell>
                              <TableCell className="font-mono text-xs">{item.attempts}</TableCell>
                              <TableCell className="max-w-[300px] truncate text-xs text-destructive" title={item.last_error || undefined}>
                                {item.last_error || "—"}
                              </TableCell>
                              <TableCell className="whitespace-nowrap font-mono text-xs text-muted-foreground">
                                {formatDateTime(item.replied_at || item.created_at)}
                              </TableCell>
                              <TableCell className="text-right whitespace-nowrap">
                                {canRetry ? (
                                  <Button
                                    variant="outline"
                                    size="sm"
                                    className="h-7 text-xs"
                                    disabled={retryingKey === key}
                                    onClick={() => void triggerRetryCommand(item.command_event_id)}
                                  >
                                    {retryingKey === key ? (
                                      <Loader2 className="mr-1 size-3 animate-spin" />
                                    ) : (
                                      <RotateCcw className="mr-1 size-3" />
                                    )}
                                    重试回复
                                  </Button>
                                ) : (
                                  <span className="text-xs text-muted-foreground">—</span>
                                )}
                              </TableCell>
                            </TableRow>
                          );
                        })}
                      </TableBody>
                    </Table>
                  )}
                </CardContent>
              </Card>
            </div>
          )}
        </TabsContent>
      </Tabs>

      {/* 任务详情弹窗 */}
      <Dialog open={selectedTask !== null} onOpenChange={(open) => !open && setSelectedTask(null)}>
        <DialogContent className="max-w-xl">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <span>任务详情</span>
              {selectedTask && <TaskStatusBadge status={selectedTask.status} />}
            </DialogTitle>
            <DialogDescription>
              查看后台任务的完整标识、执行通道、阶段进度、时间线与结果/异常信息。
            </DialogDescription>
          </DialogHeader>

          {selectedTask && (
            <div className="max-h-[70vh] space-y-4 overflow-y-auto pr-1 text-sm">
              <div className="space-y-2 rounded-lg border border-border bg-muted/30 p-3">
                <div className="flex items-center justify-between text-xs">
                  <span className="text-muted-foreground">
                    {selectedTask.progress_message || "无阶段说明"}
                  </span>
                  <span className="font-mono font-medium">
                    {selectedTask.progress_pct}% ({selectedTask.progress_current}/{selectedTask.progress_total})
                  </span>
                </div>
                <Progress value={selectedTask.progress_pct} className="h-2" />
              </div>

              <dl className="grid grid-cols-1 gap-x-4 gap-y-2.5 text-xs sm:grid-cols-2">
                <div className="sm:col-span-2">
                  <dt className="text-muted-foreground">Task ID</dt>
                  <dd className="mt-0.5 flex items-center gap-2 font-mono break-all">
                    <span>{selectedTask.task_id}</span>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="size-6 shrink-0"
                      onClick={() => void copyText(selectedTask.task_id, " Task ID")}
                      title="复制 Task ID"
                    >
                      <Copy className="size-3.5" />
                    </Button>
                  </dd>
                </div>

                <div>
                  <dt className="text-muted-foreground">任务类型</dt>
                  <dd className="mt-0.5 font-medium">
                    {taskTypeLabel(selectedTask.task_type)} ({selectedTask.task_type})
                  </dd>
                </div>

                <div>
                  <dt className="text-muted-foreground">触发来源 / 执行器</dt>
                  <dd className="mt-0.5 font-mono">
                    {selectedTask.initiated_via || "web/scheduler"}
                    {selectedTask.execution_owner ? ` · ${selectedTask.execution_owner}` : ""}
                  </dd>
                </div>

                {selectedTask.celery_id && (
                  <div className="sm:col-span-2">
                    <dt className="text-muted-foreground">Celery Task ID</dt>
                    <dd className="mt-0.5 font-mono break-all">{selectedTask.celery_id}</dd>
                  </div>
                )}

                <div>
                  <dt className="text-muted-foreground">关联组合</dt>
                  <dd className="mt-0.5">
                    {selectedTask.portfolio_id != null ? (
                      <Link
                        href={`/dashboard?id=${selectedTask.portfolio_id}`}
                        className="font-medium text-primary underline-offset-4 hover:underline"
                      >
                        {selectedTask.portfolio_name || `组合 #${selectedTask.portfolio_id}`}
                      </Link>
                    ) : (
                      "—"
                    )}
                  </dd>
                </div>

                <div>
                  <dt className="text-muted-foreground">发起用户</dt>
                  <dd className="mt-0.5">{selectedTask.owner_email || "系统自动任务"}</dd>
                </div>

                <div>
                  <dt className="text-muted-foreground">创建时间</dt>
                  <dd className="mt-0.5 font-mono">{formatDateTime(selectedTask.created_at)}</dd>
                </div>

                <div>
                  <dt className="text-muted-foreground">开始执行</dt>
                  <dd className="mt-0.5 font-mono">{formatDateTime(selectedTask.started_at)}</dd>
                </div>

                <div>
                  <dt className="text-muted-foreground">结束时间</dt>
                  <dd className="mt-0.5 font-mono">{formatDateTime(selectedTask.finished_at)}</dd>
                </div>

                <div>
                  <dt className="text-muted-foreground">总耗时</dt>
                  <dd className="mt-0.5 font-mono">{computeLiveDuration(selectedTask, nowMs)}</dd>
                </div>
              </dl>

              {selectedTask.error && (
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-medium text-destructive">错误信息</span>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-6 px-2 text-xs"
                      onClick={() => void copyText(selectedTask.error || "", "错误信息")}
                    >
                      <Copy className="mr-1 size-3" />
                      复制
                    </Button>
                  </div>
                  <pre className="max-h-44 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-destructive/30 bg-destructive/10 p-3 font-mono text-xs text-destructive">
                    {selectedTask.error}
                  </pre>
                </div>
              )}

              {selectedTask.result_summary && Object.keys(selectedTask.result_summary).length > 0 && (
                <div className="space-y-1.5">
                  <div className="text-xs font-medium text-muted-foreground">结果摘要</div>
                  <pre className="max-h-44 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-border bg-muted/40 p-3 font-mono text-xs">
                    {JSON.stringify(selectedTask.result_summary, null, 2)}
                  </pre>
                </div>
              )}
            </div>
          )}

          <DialogFooter>
            {selectedTask?.portfolio_id != null && (
              <Button asChild variant="outline">
                <Link href={`/dashboard?id=${selectedTask.portfolio_id}`}>
                  <ExternalLink className="mr-1.5 size-3.5" />
                  查看该组合
                </Link>
              </Button>
            )}
            <Button onClick={() => setSelectedTask(null)}>关闭</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
