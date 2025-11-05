# Scroll Fee Monitor

A Prometheus metrics exporter that analyzes Scroll's L1 fee structure by monitoring batch commits, finalizations, and transaction data.

## Overview

This service periodically analyzes Scroll's L1 fee data and exposes metrics for:
- Median L1 fees for all transactions
- DA attack costs (per batch and per day)
- EtherFi protocol fees
- Batch profitability
- Transaction payment behavior
- Compression ratios

## Architecture

- **Data Collection**: Fetches batch commits/finalizations from Ethereum L1, blob data from beacon chain, and transaction data from Scroll L2
- **Analysis**: Processes ~1000 batches (approximately 3 days of data) to calculate fee metrics
- **Export**: Exposes metrics via Prometheus HTTP endpoint on port 8000
- **Schedule**: Runs analysis hourly (configurable)

## Configuration

Edit `config/config.yaml` to customize:

```yaml
# Ethereum mainnet RPC URL (must support beacon API)
mainnet_url: "https://your-mainnet-rpc-url"

# Scroll L2 RPC URL
scroll_url: "https://your-scroll-rpc-url"

# ETH price in USD
eth_price: "3800"

# Number of batches to analyze (default: 1000)
batch_n: "1000"

# Analysis interval in seconds (default: 3600 = 1 hour)
interval: "3600"

# Prometheus HTTP server port
port: "8000"
```

**Important**: Your `mainnet_url` must support beacon chain API endpoints (`/eth/v1/beacon/*`) to fetch blob data.

## Usage

### Docker Compose (Recommended)

```bash
docker compose build && docker compose up -d
```

View logs:
```bash
docker logs -f scroll-fee-monitor
```

### Local Development

```bash
pip install -r requirements.txt
python app.py
```

## Prometheus Integration

Add this scrape config to your `prometheus.yml`:

```yaml
scrape_configs:
  - job_name: 'scroll-fee-monitor'
    scrape_interval: 60s
    static_configs:
      - targets:
        - 'localhost:8000'  # or your container address
```

## Metrics Exposed

| Metric Name | Type | Description |
|-------------|------|-------------|
| `feynman_l1fee_median_usd` | Gauge | Median L1 fee for all transactions (USD) |
| `feynman_da_attack_l1fee_per_batch_mean_usd` | Gauge | Mean DA attack cost per batch (USD) |
| `feynman_da_attack_l1fee_per_day_mean_usd` | Gauge | Mean DA attack cost per day (USD) |
| `feynman_ethfi_spend_l1fee_median_usd` | Gauge | Median L1 fee for EtherFi Spends contract (USD) |
| `feynman_ethfi_swap_l1fee_median_usd` | Gauge | Median L1 fee for EtherFi Swaps contract (USD) |
| `feynman_batch_l1fee_mismatch_mean_usd` | Gauge | Mean batch L1 fee profit/loss (USD) |
| `high_paying_tx_percentage` | Gauge | Percentage of transactions paying >2x basefee |
| `avg_compression_ratio` | Gauge | Average transaction compression ratio |
| `last_analysis_timestamp` | Gauge | Unix timestamp of last successful analysis |
| `analysis_duration_seconds` | Gauge | Duration of last analysis (seconds) |
| `analysis_error` | Gauge | Error status (1=error, 0=success) |

## Grafana Dashboard

Example queries for Grafana:

```promql
# Median L1 fee
feynman_l1fee_median_usd

# DA attack cost per day
feynman_da_attack_l1fee_per_day_mean_usd

# Average compression ratio
avg_compression_ratio

# Time since last analysis
(time() - last_analysis_timestamp) / 60
```

## Performance

- **First run**: Takes 5-10 minutes to analyze 1000 batches
- **Memory**: ~2-4 GB during analysis (pandas/numpy processing)
- **CPU**: Moderate usage during analysis, idle between runs
- **Storage**: Minimal (no persistent storage, all in-memory)

## Development

### Project Structure

```
.
├── app.py              # Main entry point, Prometheus exporter
├── fee_analyzer.py     # Analysis logic (batch/tx processing)
├── config/
│   └── config.yaml     # Configuration file
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

### Adding New Metrics

1. Add metric to `FeeAnalyzer.calculate_metrics()` in `fee_analyzer.py`
2. Create Prometheus gauge in `FeeMetricsExporter.__init__()` in `app.py`
3. Update gauge in `FeeMetricsExporter.update_metrics()` in `app.py`

## Troubleshooting

**Analysis takes too long:**
- Reduce `batch_n` in config (e.g., 500 batches = ~1.5 days)
- Use faster RPC endpoints

**RPC rate limiting:**
- Increase batch request sizes are hardcoded to 100
- Add delays between requests if needed

**Beacon API errors:**
- Ensure mainnet RPC supports `/eth/v1/beacon/*` endpoints
- Try a different provider (QuickNode, Alchemy with beacon access)

**Memory errors:**
- Reduce `batch_n` to analyze fewer batches
- Increase container memory limit in docker-compose

## License

MIT
