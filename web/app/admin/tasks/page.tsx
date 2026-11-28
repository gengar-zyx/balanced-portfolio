import type { Metadata } from "next";
import { AdminTasksClient } from "./AdminTasksClient";

export const metadata: Metadata = {
  title: "后台任务 · 管理后台",
  description: "Balanced Portfolio 异步计算、行情拉取与 ETL 波次任务进度监控。",
  robots: { index: false, follow: false },
};

export default function AdminTasksPage() {
  return <AdminTasksClient />;
}
