# -*- coding: utf-8 -*-

import logging
import os
import time
import yaml
import threading
from prometheus_client import Gauge, start_http_server
from fee_analyzer import FeeAnalyzer

FORMAT = '%(asctime)s - %(levelname)s - %(funcName)s - %(threadName)s - %(message)s'
DATE_FORMAT = "%Y/%m/%d %H:%M:%S %p"
logging.basicConfig(format=FORMAT, level=logging.INFO, datefmt=DATE_FORMAT)
logger = logging.getLogger(__name__)


def get_config(file):
    """Load configuration from YAML file"""
    try:
        with open(file, 'r') as f:
            config = yaml.safe_load(f)
            logger.info("Config loaded: %s" % config)
            return config
    except FileNotFoundError:
        logger.error('Config file %s does not exist' % file)
        exit(1)


class FeeMetricsExporter:
    """Prometheus exporter for Scroll fee analysis metrics"""

    def __init__(self, config):
        self.config = config
        self.mainnet_url = config['mainnet_url']
        self.scroll_url = config['scroll_url']
        self.eth_price = float(config['eth_price'])
        self.batch_n = int(config.get('batch_n', 1000))
        self.width = int(config.get('width', 5))
        self.interval = int(config.get('interval', 3600))  # Default 1 hour
        self.port = int(config.get('port', 8000))

        # Initialize Prometheus Gauges
        self.feynman_l1fee_median_gauge = Gauge(
            'feynman_l1fee_median_usd',
            'Feynman L1 fee median for all transactions (USD)'
        )
        self.feynman_da_attack_per_batch_gauge = Gauge(
            'feynman_da_attack_l1fee_per_batch_mean_usd',
            'Feynman DA attack L1 fee per batch mean (USD)'
        )
        self.feynman_da_attack_per_day_gauge = Gauge(
            'feynman_da_attack_l1fee_per_day_mean_usd',
            'Feynman DA attack L1 fee per day mean (USD)'
        )
        self.feynman_ethfi_spend_gauge = Gauge(
            'feynman_ethfi_spend_l1fee_median_usd',
            'Feynman EtherFi Spends L1 fee median (USD)'
        )
        self.feynman_ethfi_swap_gauge = Gauge(
            'feynman_ethfi_swap_l1fee_median_usd',
            'Feynman EtherFi Swaps L1 fee median (USD)'
        )
        self.feynman_batch_mismatch_gauge = Gauge(
            'feynman_batch_l1fee_mismatch_mean_usd',
            'Feynman batch L1 fee profit/loss mean (USD)'
        )
        self.high_paying_tx_gauge = Gauge(
            'high_paying_tx_percentage',
            'Percentage of transactions paying more than 2x basefee'
        )
        self.avg_compression_ratio_gauge = Gauge(
            'avg_compression_ratio',
            'Average compression ratio of transactions'
        )

        # Analysis status gauge
        self.last_analysis_timestamp = Gauge(
            'last_analysis_timestamp',
            'Unix timestamp of last successful analysis'
        )
        self.analysis_duration_seconds = Gauge(
            'analysis_duration_seconds',
            'Duration of last analysis in seconds'
        )
        self.analysis_error = Gauge(
            'analysis_error',
            'Whether last analysis had an error (1=error, 0=success)'
        )

        # Initialize analyzer
        self.analyzer = FeeAnalyzer(
            mainnet_url=self.mainnet_url,
            scroll_url=self.scroll_url,
            eth_price=self.eth_price,
            batch_n=self.batch_n,
            width=self.width
        )

    def update_metrics(self, metrics):
        """Update Prometheus gauges with calculated metrics"""
        self.feynman_l1fee_median_gauge.set(metrics['feynman_l1fee_median_usd'])
        self.feynman_da_attack_per_batch_gauge.set(metrics['feynman_da_attack_l1fee_per_batch_mean_usd'])
        self.feynman_da_attack_per_day_gauge.set(metrics['feynman_da_attack_l1fee_per_day_mean_usd'])
        self.feynman_ethfi_spend_gauge.set(metrics['feynman_ethfi_spend_l1fee_median_usd'])
        self.feynman_ethfi_swap_gauge.set(metrics['feynman_ethfi_swap_l1fee_median_usd'])
        self.feynman_batch_mismatch_gauge.set(metrics['feynman_batch_l1fee_mismatch_mean_usd'])
        self.high_paying_tx_gauge.set(metrics['high_paying_tx_percentage'])
        self.avg_compression_ratio_gauge.set(metrics['avg_compression_ratio'])

        logger.info("Metrics updated successfully")
        logger.info("  Feynman L1 fee median: $%.6f" % metrics['feynman_l1fee_median_usd'])
        logger.info("  DA attack per batch: $%.6f" % metrics['feynman_da_attack_l1fee_per_batch_mean_usd'])
        logger.info("  DA attack per day: $%.6f" % metrics['feynman_da_attack_l1fee_per_day_mean_usd'])
        logger.info("  High paying tx: %.2f%%" % metrics['high_paying_tx_percentage'])
        logger.info("  Avg compression ratio: %.3f" % metrics['avg_compression_ratio'])

    def run_analysis(self):
        """Run the fee analysis and update metrics"""
        try:
            logger.info("Starting fee analysis...")
            start_time = time.time()

            metrics = self.analyzer.run_analysis()

            duration = time.time() - start_time
            logger.info("Analysis completed in %.2f seconds" % duration)

            self.update_metrics(metrics)
            self.last_analysis_timestamp.set(time.time())
            self.analysis_duration_seconds.set(duration)
            self.analysis_error.set(0)

        except Exception as e:
            logger.error("Error during analysis: %s" % str(e), exc_info=True)
            self.analysis_error.set(1)

    def run_periodic_analysis(self):
        """Run analysis periodically in a separate thread"""
        # Sleep first to avoid duplicate analysis on startup (startup already runs once)
        logger.info("Sleeping for %d seconds until next analysis..." % self.interval)
        time.sleep(self.interval)

        while True:
            # Calculate when next analysis should start (interval from now)
            next_run_time = time.time() + self.interval

            # Run the analysis
            self.run_analysis()

            # Sleep until the next scheduled run time
            # This ensures consistent interval between analysis starts
            sleep_duration = next_run_time - time.time()
            if sleep_duration > 0:
                logger.info("Sleeping for %.2f seconds until next analysis..." % sleep_duration)
                time.sleep(sleep_duration)
            else:
                logger.warning("Analysis took longer than interval (%d seconds)! Running again immediately." % self.interval)

    def start(self):
        """Start the metrics exporter"""
        logger.info("Starting Scroll Fee Metrics Exporter on port %d" % self.port)
        logger.info("Analysis will run every %d seconds (%d hours)" % (self.interval, self.interval / 3600))

        # Start Prometheus HTTP server
        start_http_server(self.port)
        logger.info("Prometheus HTTP server started on port %d" % self.port)

        # Run first analysis immediately
        self.run_analysis()

        # Start periodic analysis in background thread
        analysis_thread = threading.Thread(target=self.run_periodic_analysis, daemon=True)
        analysis_thread.start()

        # Keep main thread alive
        try:
            while True:
                time.sleep(60)
        except KeyboardInterrupt:
            logger.info("Shutting down...")


if __name__ == '__main__':
    absdir = os.path.dirname(os.path.realpath(__file__))
    config_file = absdir + os.sep + "config/config.yaml"
    config = get_config(config_file)

    exporter = FeeMetricsExporter(config)
    exporter.start()
