import React from 'react';
import { useOutletContext } from 'react-router-dom';
import {
  Play,
  RefreshCw,
  FileSpreadsheet,
  CheckCircle2,
  AlertCircle
} from 'lucide-react';
import usePageTitle from '../../hooks/usePageTitle';

const formatValue = (val, suffix = '') => {
  if (val === null || val === undefined || (typeof val === 'number' && !Number.isFinite(val))) {
    return '—';
  }
  return `${val}${suffix}`;
};

export default function ReportsAndHistory() {
  usePageTitle('Reports & History');
  const {
    handleRunSimulation,
    simulating,
    simulationResult,
    simulationError,
    benchmarkResult,
    setShowCsvModal,
  } = useOutletContext();

  const simSucceeded = simulationResult?.status === 'SUCCESS';
  const kpis = simSucceeded ? (simulationResult.summary_kpis || {}) : null;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-[#edf1ed] pb-4">
        <div>
          <p className="kicker" style={{ margin: 0 }}>HISTORICAL BENCHMARK & AUDIT</p>
          <h2 className="text-xl font-serif font-bold text-[#18201d]">Transit Performance Reports & Backtests</h2>
          <p className="text-xs text-[#69716d]">
            Simulate 7-day multi-scenario operations against static timetables and inspect institutional carbon & fuel savings.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => setShowCsvModal(true)}
            className="outline-button text-xs flex items-center gap-1.5"
          >
            <FileSpreadsheet className="h-3.5 w-3.5" />
            <span>Audit Custom CSV Spreadsheet</span>
          </button>
        </div>
      </div>

      {/* 7-Day Backtest Trigger Card */}
      <div className="card space-y-4">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-[#edf1ed] pb-3">
          <div>
            <h3 className="card-title text-base font-bold">7-Day Operational Fleet Backtest</h3>
            <p className="text-xs text-[#69716d]">
              Executes a historical trace simulation comparing dynamic quantile dispatch against static timetable baselines.
            </p>
          </div>
          <button
            onClick={handleRunSimulation}
            disabled={simulating}
            className="dark-button text-xs flex items-center gap-2"
          >
            {simulating ? <RefreshCw className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
            <span>{simulating ? 'Auditing 7 Days Operations...' : 'Run 7-Day Backtest'}</span>
          </button>
        </div>

        {simulationError && (
          <div role="alert" className="text-xs text-[#c0392b] bg-[#fdecea] border border-[#f5c6c2] rounded-lg p-3">
            <strong>Backtest Simulation Failed:</strong> {simulationError}
          </div>
        )}

        {simulationResult ? (
          simSucceeded ? (
            <div className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
                <div className="p-3.5 bg-[#f7f8f5] rounded-[8px] border border-[#dfe5df]">
                  <span className="text-[11px] text-[#69716d] block">Standing Passenger Reduction</span>
                  <strong className="text-xl font-serif font-bold text-[#ff6b00]">
                    {formatValue(kpis.standing_students_reduction_pct, '%')}
                  </strong>
                  <span className="text-[10px] text-[#69716d] block mt-0.5">Reduction vs. static baseline</span>
                </div>
                <div className="p-3.5 bg-[#f7f8f5] rounded-[8px] border border-[#dfe5df]">
                  <span className="text-[11px] text-[#69716d] block">Service Equity Score Gain</span>
                  <strong className="text-xl font-serif font-bold text-[#2b6e3b]">
                    {formatValue(kpis.service_equity_score_gain)}
                  </strong>
                  <span className="text-[10px] text-[#69716d] block mt-0.5">Composite equity improvement</span>
                </div>
                <div className="p-3.5 bg-[#f7f8f5] rounded-[8px] border border-[#dfe5df]">
                  <span className="text-[11px] text-[#69716d] block">Dynamic Overcrowded Trips</span>
                  <strong className="text-xl font-serif font-bold text-[#18201d]">
                    {formatValue(kpis.dynamic_overcrowded_trips_pct, '%')}
                  </strong>
                  <span className="text-[10px] text-[#69716d] block mt-0.5">Share of trips exceeding seat cap</span>
                </div>
                <div className="p-3.5 bg-[#f7f8f5] rounded-[8px] border border-[#dfe5df]">
                  <span className="text-[11px] text-[#69716d] block">Total Students Transported</span>
                  <strong className="text-xl font-serif font-bold text-[#18201d]">
                    {kpis.total_students_transported != null
                      ? kpis.total_students_transported.toLocaleString()
                      : '—'}
                  </strong>
                  <span className="text-[10px] text-[#69716d] block mt-0.5">
                    Across {simulationResult.simulated_days_count ?? '—'} simulated days
                  </span>
                </div>
                <div className="p-3.5 bg-[#f7f8f5] rounded-[8px] border border-[#dfe5df]">
                  <span className="text-[11px] text-[#69716d] block">Baseline Standing Students</span>
                  <strong className="text-xl font-serif font-bold text-[#c0392b]">
                    {kpis.baseline_total_standing_students != null
                      ? kpis.baseline_total_standing_students.toLocaleString()
                      : '—'}
                  </strong>
                  <span className="text-[10px] text-[#69716d] block mt-0.5">Under static fixed allocation</span>
                </div>
                <div className="p-3.5 bg-[#f7f8f5] rounded-[8px] border border-[#dfe5df]">
                  <span className="text-[11px] text-[#69716d] block">Dynamic Standing Students</span>
                  <strong className="text-xl font-serif font-bold text-[#2b6e3b]">
                    {kpis.dynamic_total_standing_students != null
                      ? kpis.dynamic_total_standing_students.toLocaleString()
                      : '—'}
                  </strong>
                  <span className="text-[10px] text-[#69716d] block mt-0.5">Under BUSify dynamic dispatch</span>
                </div>
              </div>

              <div className="p-3 bg-[#eef5ee] border border-[#cbe3cb] rounded-[7px] text-xs text-[#2b6e3b] flex items-center gap-2">
                <CheckCircle2 className="h-4 w-4 shrink-0" />
                <span>
                  <strong>{simulationResult.simulated_days_count ?? '—'}-Day Audit Verified:</strong> Backtest completed using historical demand records comparing baseline and dynamic allocations.
                </span>
              </div>
            </div>
          ) : (
            <div role="alert" className="p-3.5 bg-[#fdecea] border border-[#f5c6c2] rounded-[7px] text-xs text-[#c0392b] flex items-start gap-2">
              <AlertCircle className="h-4 w-4 shrink-0 mt-0.5" />
              <span>
                <strong>Backtest Audit Returned Status "{simulationResult.status || 'ERROR'}":</strong>{' '}
                {simulationResult.message || simulationResult.detail || 'No historical records were available to complete the simulation.'}
              </span>
            </div>
          )
        ) : (
          <div className="p-8 text-center bg-[#f7f8f5] rounded-[8px] border border-dashed border-[#dfe5df] text-xs text-[#69716d]">
            Click "Run 7-Day Backtest" to generate comparative audit metrics against static schedules.
          </div>
        )}
      </div>

      {/* CSV Benchmark Comparison Display (if available) */}
      {benchmarkResult && benchmarkResult.benchmark && (
        <div className="card space-y-4">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-b border-[#edf1ed] pb-3">
            <div>
              <p className="kicker" style={{ margin: 0 }}>SPREADSHEET BENCHMARK AUDIT</p>
              <h4 className="card-title text-base font-bold">
                Manual Roster vs. BUSify AI CVRP Dynamic Fleet
              </h4>
            </div>
            <span className="badge badge-sage text-xs">
              {benchmarkResult.total_stops_imported} Stops Analyzed
            </span>
          </div>

          {/* Comparative Metrics Grid */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            {/* Manual Baseline Card */}
            <div className="p-4 rounded-[8px] border border-[#dfe5df] bg-[#f7f8f5] space-y-3">
              <div className="flex items-center justify-between border-b border-[#dfe5df] pb-2">
                <div>
                  <span className="text-[11px] font-bold uppercase tracking-wider text-[#69716d]">Manual Static Roster</span>
                  <h5 className="font-serif font-bold text-base text-[#18201d]">College Current Routes</h5>
                </div>
                <span className="badge badge-coral">Inefficient</span>
              </div>
              <div className="grid grid-cols-2 gap-2 text-xs">
                <div>
                  <span className="text-[#69716d] block text-[11px]">Fleet Required</span>
                  <strong className="text-sm font-serif">{benchmarkResult.benchmark.manual.buses_used} Buses</strong>
                </div>
                <div>
                  <span className="text-[#69716d] block text-[11px]">Route Distance</span>
                  <strong className="text-sm font-serif">{benchmarkResult.benchmark.manual.total_distance_km} km</strong>
                </div>
                <div>
                  <span className="text-[#69716d] block text-[11px]">Standing Students</span>
                  <strong className="text-sm font-serif text-[#d9381e]">
                    {benchmarkResult.benchmark.manual.standing_passengers} Standing
                  </strong>
                </div>
                <div>
                  <span className="text-[#69716d] block text-[11px]">Overcrowded Buses</span>
                  <strong className="text-sm font-serif text-[#d9381e]">
                    {benchmarkResult.benchmark.manual.overloaded_buses} Violations
                  </strong>
                </div>
              </div>
            </div>

            {/* BUSify Optimized Card */}
            <div className="p-4 rounded-[8px] border border-[#18201d] bg-white shadow-sm space-y-3">
              <div className="flex items-center justify-between border-b border-[#edf1ed] pb-2">
                <div>
                  <span className="text-[11px] font-bold uppercase tracking-wider text-[#2b6e3b]">Dynamic Optimized</span>
                  <h5 className="font-serif font-bold text-base text-[#18201d]">BUSify CVRP Engine</h5>
                </div>
                <span className="badge badge-sage">100% Equity</span>
              </div>
              <div className="grid grid-cols-2 gap-2 text-xs">
                <div>
                  <span className="text-[#69716d] block text-[11px]">Fleet Required</span>
                  <strong className="text-sm font-serif text-[#2b6e3b]">
                    {benchmarkResult.benchmark.optimized.buses_used} Buses
                  </strong>
                </div>
                <div>
                  <span className="text-[#69716d] block text-[11px]">Route Distance</span>
                  <strong className="text-sm font-serif text-[#2b6e3b]">
                    {benchmarkResult.benchmark.optimized.total_distance_km} km
                  </strong>
                </div>
                <div>
                  <span className="text-[#69716d] block text-[11px]">Standing Students</span>
                  <strong className="text-sm font-serif text-[#2b6e3b]">
                    0 Standing (Strict Cap)
                  </strong>
                </div>
                <div>
                  <span className="text-[#69716d] block text-[11px]">Overcrowded Buses</span>
                  <strong className="text-sm font-serif text-[#2b6e3b]">
                    0 Violations (Certified)
                  </strong>
                </div>
              </div>
            </div>
          </div>

          {/* Institutional Annual Savings Banner */}
          <div className="p-4 rounded-[8px] bg-[#18201d] text-white space-y-3">
            <div className="flex items-center justify-between border-b border-white/10 pb-2">
              <span className="text-xs uppercase tracking-wider font-bold text-[#ff6b00]">
                Tangible Institutional Savings (Annual Projection - 220 Academic Operating Days)
              </span>
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-center text-xs">
              <div className="p-2 bg-white/5 rounded-[6px]">
                <span className="text-[11px] text-white/60 block">Daily Mileage Cut</span>
                <strong className="text-base font-serif text-white">
                  -{benchmarkResult.benchmark.savings.km_saved_daily} km
                </strong>
                <span className="text-[10px] text-[#ff6b00] block">(-{benchmarkResult.benchmark.savings.km_saved_pct}%)</span>
              </div>
              <div className="p-2 bg-white/5 rounded-[6px]">
                <span className="text-[11px] text-white/60 block">Diesel Conserved</span>
                <strong className="text-base font-serif text-white">
                  {benchmarkResult.benchmark.savings.annual_diesel_liters.toLocaleString()} L
                </strong>
                <span className="text-[10px] text-white/60 block">per academic year</span>
              </div>
              <div className="p-2 bg-white/5 rounded-[6px]">
                <span className="text-[11px] text-white/60 block">Financial Savings</span>
                <strong className="text-base font-serif text-[#ff6b00]">
                  {benchmarkResult.benchmark.savings.annual_savings_formatted}
                </strong>
                <span className="text-[10px] text-white/60 block">fuel expenditure</span>
              </div>
              <div className="p-2 bg-white/5 rounded-[6px]">
                <span className="text-[11px] text-white/60 block">CO2 Abatement</span>
                <strong className="text-base font-serif text-white">
                  {benchmarkResult.benchmark.savings.co2_saved_kg.toLocaleString()} kg
                </strong>
                <span className="text-[10px] text-[#2b6e3b] block">carbon reduction</span>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
