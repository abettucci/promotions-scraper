"use client"

import { useState, useCallback } from "react"
import { useQuery } from "@tanstack/react-query"
import Link from "next/link"
import { useRouter } from "next/navigation"
import { CalendarDays, AlertCircle, CreditCard, ShoppingCart, Fuel, ArrowUpRight, Check, Tag, TrainFront, ShoppingBasket, ScanBarcode, Pill, Plane } from "lucide-react"
import { api } from "@/lib/api"
import { useAuthStore } from "@/lib/auth"
import type { FilterState, Category, DayCode } from "@/lib/types"
import { FilterBar } from "@/components/FilterBar"
import { PromoGrid } from "@/components/PromoGrid"
import { StatsBar } from "@/components/StatsBar"
import { Button } from "@/components/ui/button"
import { UserMenu } from "@/components/UserMenu"
import { PromoAssistant } from "@/components/PromoAssistant"
import { SupportProject } from "@/components/SupportProject"

const DEFAULT_FILTERS: FilterState = {
  supermarket: [], chain_tier: "", bank: [], province: "", days: [], search: "", discount_type: "",
  state: "activa", modality: [], mobility_kind: "", page: 1,
}

const DAY_CODES: DayCode[] = ["domingo", "lunes", "martes", "miércoles", "jueves", "viernes", "sábado"]
const todayCode: DayCode = DAY_CODES[new Date().getDay()]

export default function Home() {
  const [category, setCategory] = useState<Category>("supermarket")
  const [filters, setFilters] = useState<FilterState>(DEFAULT_FILTERS)
  const [myPromosMode, setMyPromosMode] = useState(false)
  const { user, token } = useAuthStore()
  const router = useRouter()
  const hasPaymentMethods = (user?.payment_methods?.length ?? 0) > 0
  const todayOnly = filters.days.length === 1 && filters.days[0] === todayCode

  const updateFilters = useCallback((partial: Partial<FilterState>) => {
    setFilters((prev) => ({ ...prev, ...partial }))
    setMyPromosMode(false)
  }, [])

  const resetFilters = useCallback(() => {
    setFilters(DEFAULT_FILTERS)
    setMyPromosMode(false)
  }, [])

  const toggleTodayOnly = useCallback(() => {
    setFilters((prev) => ({ ...prev, days: todayOnly ? [] : [todayCode], page: 1 }))
    setMyPromosMode(false)
  }, [todayOnly])

  const { data: stats, isLoading: statsLoading } = useQuery({ queryKey: ["stats"], queryFn: api.getStats })
  const { data: banks = [] } = useQuery({
    queryKey: ["banks", category, filters.supermarket, filters.chain_tier, filters.province, filters.days, filters.discount_type, filters.state, filters.modality, filters.mobility_kind, filters.search],
    queryFn: () => api.getBanks({
      category, supermarket: filters.supermarket.join(",") || undefined, province: filters.province || undefined,
      day: filters.days.length ? filters.days.join(",") : undefined,
      discount_type: filters.discount_type || undefined, state: filters.state || undefined,
      modality: filters.modality.length ? filters.modality.join(",") : undefined,
      mobility_kind: filters.mobility_kind || undefined,
      search: filters.search || undefined,
      chain_tier: category === "supermarket" ? filters.chain_tier || undefined : undefined,
    }),
  })
  const { data: supermarkets = [] } = useQuery({
    queryKey: ["supermarkets", category, filters.bank, filters.chain_tier, filters.province, filters.days, filters.discount_type, filters.state, filters.modality, filters.mobility_kind, filters.search],
    queryFn: () => api.getSupermarkets(category, {
      bank: filters.bank.join(",") || undefined, province: filters.province || undefined,
      day: filters.days.length ? filters.days.join(",") : undefined,
      discount_type: filters.discount_type || undefined,
      state: filters.state || undefined,
      modality: filters.modality.length ? filters.modality.join(",") : undefined,
      mobility_kind: filters.mobility_kind || undefined,
      search: filters.search || undefined,
      chain_tier: category === "supermarket" ? filters.chain_tier || undefined : undefined,
    }),
  })
  const { data: promos, isLoading: promosLoading, isFetching, error } = useQuery({
    queryKey: ["promotions", filters, myPromosMode, category],
    queryFn: () => {
      if (myPromosMode && token) {
        return api.getMyPromotions(token, true, category).then((r) => ({ total: r.total, page: 1, page_size: r.total, pages: 1, data: r.by_supermarket.flatMap((s) => s.promotions) }))
      }
      return api.getPromotions({
        supermarket: filters.supermarket.join(",") || undefined, bank: filters.bank.join(",") || undefined,
        province: filters.province || undefined,
        day: filters.days.length ? filters.days.join(",") : undefined, search: filters.search || undefined,
        discount_type: filters.discount_type || undefined, state: filters.state || undefined,
        modality: filters.modality.length ? filters.modality.join(",") : undefined,
        category, mobility_kind: filters.mobility_kind || undefined, page: filters.page, page_size: 24,
        chain_tier: category === "supermarket" ? filters.chain_tier || undefined : undefined,
      })
    },
  })

  const todayLabel = new Date().toLocaleDateString("es-AR", { weekday: "long" })
  const todayDate = new Date().toLocaleDateString("es-AR", { day: "numeric", month: "long" })

  function chooseCategory(next: Category) {
    setCategory(next)
    setFilters(DEFAULT_FILTERS)
    setMyPromosMode(false)
  }

  return (
    <div className="min-h-dvh overflow-x-hidden">
      <a href="#promotions" className="sr-only focus:not-sr-only focus:absolute focus:left-4 focus:top-4 focus:z-50 focus:rounded-lg focus:bg-white focus:px-4 focus:py-2 focus:text-[#102a4c]">Ir a promociones</a>
      <header className="sticky top-0 z-30 border-b border-[#dbe4ee]/80 bg-[#f5f7fb]/90 backdrop-blur-xl">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-2 px-4 py-3 sm:px-6">
            <Link href="/" className="order-0 display flex shrink-0 items-center gap-2 text-base font-semibold tracking-[-0.05em] text-[#102a4c]" aria-label="Ir al inicio de PromoAR">
              <span className="grid h-7 w-7 place-items-center rounded-lg bg-[#102a4c] text-xs font-bold text-[#b8f36b]">P</span>
              <span className="hidden sm:inline">PROMOAR</span>
            </Link>
            <nav aria-label="Navegación principal" className="order-3 flex min-w-0 w-full flex-nowrap items-center gap-1 overflow-x-auto rounded-xl border border-border bg-card p-1 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden xl:order-1 xl:ml-3 xl:w-auto xl:flex-1">
              <button onClick={() => chooseCategory("supermarket")} aria-pressed={category === "supermarket"} className={`inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-xs font-semibold transition-colors sm:px-3 sm:text-sm ${category === "supermarket" ? "bg-[#102a4c] text-white" : "text-[#52657d] hover:bg-[#edf2f7] hover:text-[#102a4c]"}`}>
                <ShoppingCart className="h-3.5 w-3.5" aria-hidden="true" /><span className="hidden sm:inline">Supermercados</span><span className="sm:hidden">Súper</span>
              </button>
              <button onClick={() => chooseCategory("fuel")} aria-pressed={category === "fuel"} className={`inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-xs font-semibold transition-colors sm:px-3 sm:text-sm ${category === "fuel" ? "bg-[#102a4c] text-white" : "text-[#52657d] hover:bg-[#edf2f7] hover:text-[#102a4c]"}`}>
                <Fuel className="h-3.5 w-3.5" aria-hidden="true" /><span>Combustible</span>
              </button>
              <button onClick={() => chooseCategory("mobility")} aria-pressed={category === "mobility"} className={`inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-xs font-semibold transition-colors sm:px-3 sm:text-sm ${category === "mobility" ? "bg-[#102a4c] text-white" : "text-[#52657d] hover:bg-[#edf2f7] hover:text-[#102a4c]"}`}>
                <TrainFront className="h-3.5 w-3.5" aria-hidden="true" /><span>Movilidad</span>
              </button>
              <button onClick={() => chooseCategory("travel")} aria-pressed={category === "travel"} className={`inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-xs font-semibold transition-colors sm:px-3 sm:text-sm ${category === "travel" ? "bg-[#102a4c] text-white" : "text-[#52657d] hover:bg-[#edf2f7] hover:text-[#102a4c]"}`}>
                <Plane className="h-3.5 w-3.5" aria-hidden="true" /><span>Viajes</span>
              </button>
              <Link href="/farmacia" className="inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-xs font-semibold text-[#52657d] transition-colors hover:bg-[#edf2f7] hover:text-[#102a4c] sm:px-3 sm:text-sm">
                <Pill className="h-3.5 w-3.5" aria-hidden="true" /><span>Farmacia</span>
              </Link>
              <Link href="/precios" className="inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-xs font-semibold text-[#52657d] transition-colors hover:bg-[#edf2f7] hover:text-[#102a4c] sm:px-3 sm:text-sm">
                <Tag className="h-3.5 w-3.5" aria-hidden="true" /><span>Precios</span>
              </Link>
              <Link href="/escanear" className="inline-flex min-h-9 shrink-0 items-center gap-1.5 rounded-lg bg-[#102a4c] px-3 text-xs font-semibold text-white transition-colors hover:bg-[#1d4169] sm:text-sm">
                <ScanBarcode className="h-4 w-4 text-[#b8f36b]" aria-hidden="true" /><span>Escanear</span>
              </Link>
              <Link href="/watchlist" title="Armar lista habitual y recibir alertas de precios" className="inline-flex min-h-9 shrink-0 items-center justify-center gap-1.5 rounded-lg bg-accent px-3 text-xs font-semibold text-accent-foreground transition-opacity hover:opacity-85 sm:text-sm">
                <ShoppingBasket className="h-4 w-4" aria-hidden="true" /><span>Lista habitual</span>
              </Link>
              <Link href="/purchases" className="inline-flex min-h-9 shrink-0 items-center rounded-lg px-3 text-xs font-semibold text-muted-foreground hover:bg-secondary sm:text-sm">Mis compras</Link>
            </nav>
          <div className="order-2 ml-auto flex shrink-0 items-center gap-1.5 sm:gap-2 xl:order-2">
            <Button variant="outline" size="sm" onClick={toggleTodayOnly} className={`hidden min-h-9 border-[#cbd8e6] bg-white text-[#102a4c] hover:bg-[#edf2f7] md:inline-flex ${todayOnly ? "border-[#102a4c] bg-[#102a4c] text-white hover:bg-[#102a4c] hover:text-white" : ""}`}>
              <CalendarDays className="h-3.5 w-3.5" /> Hoy
            </Button>
            {user && <Button variant={myPromosMode ? "default" : "outline"} size="sm" onClick={() => { if (!hasPaymentMethods) { router.push("/profile"); return } setMyPromosMode((value) => !value); setFilters(DEFAULT_FILTERS) }} className="hidden min-h-9 border-[#cbd8e6] bg-white text-[#102a4c] hover:bg-[#edf2f7] sm:inline-flex"><CreditCard className="h-3.5 w-3.5" /> Mis promos</Button>}
            <UserMenu />
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl space-y-7 px-4 py-6 sm:px-6 sm:py-10">
        <section className="enter relative overflow-hidden rounded-[1.5rem] bg-[#102a4c] px-6 py-8 text-white sm:px-10 sm:py-11">
          <div className="pointer-events-none absolute inset-y-0 right-0 w-[45%] bg-[linear-gradient(135deg,transparent_0%,rgb(184_243_107_/_0.16)_100%)]" />
          <div className="relative grid items-end gap-8 lg:grid-cols-[1.25fr_.75fr]">
            <div className="max-w-2xl">
              <p className="mb-4 inline-flex items-center gap-2 text-xs font-semibold text-[#b8f36b]"><span className="h-1.5 w-1.5 rounded-full bg-[#b8f36b]" /> Datos actualizados · {todayDate}</p>
              <h1 className="display max-w-xl text-4xl font-semibold leading-[1.06] tracking-[-0.06em] sm:text-6xl">Pagá mejor en cada compra.</h1>
              <p className="mt-5 max-w-lg text-base leading-relaxed text-[#d9e3ef]">{category === "mobility" ? "Beneficios públicos para viajar, con medio de pago, cobertura y condiciones antes de subir." : "Promociones bancarias de supermercados y combustible, con condiciones, topes y días para decidir antes de llegar a la caja."}</p>
              <div className="mt-7 flex flex-wrap gap-3">
                <button onClick={toggleTodayOnly} className="inline-flex min-h-11 items-center gap-2 rounded-xl bg-[#b8f36b] px-4 text-sm font-semibold text-[#102a4c] transition-colors hover:bg-[#d4ff9e]">Ver las de hoy <ArrowUpRight className="h-4 w-4" /></button>
                <Link href="/watchlist" className="inline-flex min-h-11 items-center gap-2 rounded-xl border border-white/30 bg-white/10 px-4 text-sm font-semibold text-white transition-colors hover:border-[#b8f36b] hover:bg-white/15">
                  <ShoppingBasket className="h-4 w-4 text-[#b8f36b]" /> Mi lista habitual · precios y alertas
                </Link>
              </div>
            </div>
            <aside className="grid gap-px overflow-hidden rounded-2xl border border-white/15 bg-white/10 backdrop-blur-sm sm:grid-cols-3 lg:grid-cols-1" aria-label="Resumen de PromoAR">
              <div className="p-4"><p className="text-[11px] font-medium uppercase tracking-[0.12em] text-[#b8f36b]">Categoría</p><p className="mt-1 text-lg font-semibold">{category === "fuel" ? "Combustible" : category === "mobility" ? "Movilidad" : "Supermercados"}</p></div>
              <div className="border-white/10 p-4 sm:border-l lg:border-l-0 lg:border-t"><p className="text-[11px] font-medium uppercase tracking-[0.12em] text-[#b8f36b]">Promos activas</p><p className="mt-1 text-lg font-semibold">{statsLoading ? "…" : (stats?.by_category?.[category] ?? 0).toLocaleString("es-AR")}</p></div>
              <div className="border-white/10 p-4 sm:border-l lg:border-l-0 lg:border-t"><p className="text-[11px] font-medium uppercase tracking-[0.12em] text-[#b8f36b]">Buscá por</p><p className="mt-1 text-sm font-medium">Banco, día o comercio</p></div>
            </aside>
          </div>
        </section>

        <Link href="/watchlist" className="flex flex-col gap-4 rounded-2xl border border-border bg-card p-5 text-card-foreground shadow-sm transition-colors hover:border-ring sm:flex-row sm:items-center sm:justify-between sm:p-6">
          <div className="flex items-start gap-4">
            <span className="grid h-12 w-12 shrink-0 place-items-center rounded-xl bg-accent text-accent-foreground"><ShoppingBasket className="h-6 w-6" aria-hidden="true" /></span>
            <div><h2 className="display text-lg font-semibold tracking-tight">Armá tu lista de súper habitual</h2><p className="mt-1 max-w-xl text-sm text-muted-foreground">Guardá hasta 100 productos. Monitoreá precios y recibí avisos cuando bajen o una promoción mejore tu compra.</p></div>
          </div>
          <span className="inline-flex shrink-0 items-center gap-2 self-start text-sm font-semibold text-primary sm:self-center">Armar mi lista <ArrowUpRight className="h-4 w-4" aria-hidden="true" /></span>
        </Link>

        <div className="grid gap-3 text-sm text-[#52657d] sm:grid-cols-3">
          {["Vigencia y condiciones a la vista", "Topes y medios de pago claros", "Datos extraídos de sitios oficiales"].map((item) => <p key={item} className="flex items-center gap-2"><Check className="h-4 w-4 shrink-0 text-[#2758d8]" aria-hidden="true" />{item}</p>)}
        </div>

        <StatsBar stats={stats ?? null} loading={statsLoading} category={category} />

        {!myPromosMode && <section className="surface enter relative z-20 rounded-2xl p-4 sm:p-6" style={{ animationDelay: "70ms" }}><div className="mb-5 flex items-end justify-between gap-4"><div><p className="eyebrow">Explorá beneficios</p><h2 className="display mt-1 text-xl font-semibold tracking-[-0.045em] text-[#102a4c]">Encontrá cómo te conviene pagar</h2></div><button onClick={toggleTodayOnly} className="hidden text-sm font-semibold text-[#2758d8] hover:text-[#102a4c] sm:block">Solo hoy</button></div><FilterBar key={category} filters={filters} banks={banks} supermarkets={supermarkets} category={category} onChange={updateFilters} onReset={resetFilters} totalResults={promos?.total ?? 0} loading={isFetching} /></section>}

        {myPromosMode && <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[#b8f36b] bg-[#efffdc] px-4 py-3 text-[#102a4c]"><p className="text-sm font-medium"><span className="font-semibold">Tus promos de {todayLabel}</span> · {promos?.total ?? 0} resultados para tus medios de pago</p><Button variant="ghost" size="sm" onClick={resetFilters} className="text-[#102a4c] hover:bg-[#dff5bd]">Ver todas</Button></div>}

        {error && <div role="alert" className="flex items-start gap-3 rounded-xl border border-[#f0b7b2] bg-[#fff3f2] px-4 py-3 text-sm text-[#8f2d28]"><AlertCircle className="mt-0.5 h-4 w-4 shrink-0" /><span>No se pudo conectar con la API. Verificá que el backend esté corriendo y reintentá.</span></div>}

        <div id="promotions"><PromoGrid promotions={promos?.data ?? []} loading={promosLoading || isFetching} page={promos?.page ?? 1} pages={promos?.pages ?? 1} total={promos?.total ?? 0} layout={filters.supermarket.length === 1 ? "table" : "grid"} marketName={filters.supermarket.length === 1 ? filters.supermarket[0] : undefined} onPageChange={(page) => updateFilters({ page })} /></div>
        <SupportProject />
      </main>

      <footer className="mx-auto mt-10 max-w-7xl border-t border-[#dbe4ee] px-4 py-7 text-sm text-[#52657d] sm:px-6"><span className="display mr-2 font-semibold tracking-[-0.04em] text-[#102a4c]">PROMOAR</span> Información extraída de sitios oficiales. Confirmá las condiciones antes de pagar.</footer>
      <PromoAssistant token={token} />
    </div>
  )
}
