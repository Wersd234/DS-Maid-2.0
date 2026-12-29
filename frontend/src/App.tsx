import { Anchor, Cable, Server, Waves } from "lucide-react";

const cards = [
  {
    icon: Server,
    title: "Backend",
    detail: "Python 3.12 · FastAPI · Pydantic v2",
  },
  {
    icon: Cable,
    title: "Frontend",
    detail: "React 18 · TypeScript 5 · Vite · Tailwind CSS",
  },
  {
    icon: Anchor,
    title: "External Assets",
    detail: "VRM / Live2D mounted at /assets-static",
  },
];

export default function App() {
  return (
    <div className="min-h-screen bg-abyss text-cream">
      <div className="pointer-events-none fixed inset-0 bg-[radial-gradient(ellipse_at_top,_rgba(212,175,106,0.12),_transparent_55%)]" />
      <main className="relative mx-auto flex min-h-screen max-w-5xl flex-col justify-center px-6 py-12">
        <header className="mb-10">
          <div className="mb-4 inline-flex items-center gap-2 rounded-full border border-gold/40 bg-sea/70 px-3 py-1 text-xs font-medium tracking-wide text-gold backdrop-blur">
            <Waves className="h-3.5 w-3.5" />
            Milestone 1 · 底层骨架
          </div>
          <h1 className="text-4xl font-semibold tracking-tight sm:text-5xl">
            DeepSeek 鲸鱼娘
            <span className="text-gold"> · </span>
            AI 女仆管家
          </h1>
          <p className="mt-3 max-w-2xl text-sm leading-relaxed text-cream/70 sm:text-base">
            深海航海小屋已点亮。仓库骨架、Docker 编排与健康检查接口均已就绪，
            下一步将接入 VRM 1.0 / Live2D 双引擎舞台。
          </p>
        </header>

        <section className="grid gap-4 sm:grid-cols-3">
          {cards.map(({ icon: Icon, title, detail }) => (
            <article
              key={title}
              className="rounded-2xl border border-cream/10 bg-sea/60 p-5 backdrop-blur"
            >
              <div className="mb-3 flex h-9 w-9 items-center justify-center rounded-lg bg-gold/10 text-gold">
                <Icon className="h-4 w-4" />
              </div>
              <h2 className="text-sm font-semibold text-cream">{title}</h2>
              <p className="mt-1 text-xs leading-relaxed text-cream/60">{detail}</p>
            </article>
          ))}
        </section>

        <footer className="mt-12 flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-cream/10 pt-5 text-xs text-cream/50">
          <span>健康检查</span>
          <code className="rounded-md bg-sea/80 px-2 py-1 font-mono text-gold">
            GET /api/health
          </code>
          <span>·</span>
          <span>版本 0.1.0</span>
        </footer>
      </main>
    </div>
  );
}
