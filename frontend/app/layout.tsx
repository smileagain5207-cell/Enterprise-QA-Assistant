import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "企业知识库 · RAG",
  description: "BM25 关键词 + 向量语义混合检索的企业知识库问答系统",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
