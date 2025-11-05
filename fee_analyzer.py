import rlp
import math
import numpy as np
import pandas as pd
import zstandard as zstd
import requests
from web3 import Web3
from hashlib import sha256
from tqdm.auto import tqdm


class FeeAnalyzer:
    """Analyzes Scroll's L1 fee structure and calculates key metrics"""

    ZSTD_MAGIC = b'\x28\xb5\x2f\xfd'

    rollup_abi = [
        {
            "anonymous": False,
            "inputs": [
                {"indexed": True, "internalType": "uint256", "name": "batchIndex", "type": "uint256"},
                {"indexed": True, "internalType": "bytes32", "name": "batchHash", "type": "bytes32"}
            ],
            "name": "CommitBatch",
            "type": "event"
        },
        {
            "anonymous": False,
            "inputs": [
                {"indexed": True, "internalType": "uint256", "name": "batchIndex", "type": "uint256"},
                {"indexed": True, "internalType": "bytes32", "name": "batchHash", "type": "bytes32"},
                {"indexed": False, "internalType": "bytes32", "name": "stateRoot", "type": "bytes32"},
                {"indexed": False, "internalType": "bytes32", "name": "withdrawRoot", "type": "bytes32"}
            ],
            "name": "FinalizeBatch",
            "type": "event"
        },
    ]

    def __init__(self, mainnet_url, scroll_url, eth_price, batch_n=1000, width=5):
        self.mainnet_url = mainnet_url
        self.scroll_url = scroll_url
        self.eth_price = eth_price
        self.batch_n = batch_n
        self.width = width

        # Initialize Web3 connections
        self.w3 = Web3(Web3.HTTPProvider(mainnet_url))
        self.scroll_w3 = Web3(Web3.HTTPProvider(scroll_url))

        # Initialize contracts
        rollup_contract_address = Web3.to_checksum_address("0xa13BAF47339d63B743e7Da8741db5456DAc1E556")
        self.rollup_contract = self.w3.eth.contract(address=rollup_contract_address, abi=self.rollup_abi)

        # Cache
        self.indexed_block = {}
        self.indexed_blob = {}
        self.tx_to_receipt = {}

        # State
        self.cur_slot = None
        self.cur_block = None

    def get_raw_transaction_from_structured(tx):
        tx_type = tx.get('type')
        if tx_type == 126:
            elements = [
                bytes.fromhex(tx.queueIndex[2:].rjust(6, "0")), 
                tx.gas.to_bytes(max(1, math.ceil(tx.gas.bit_length() / 8)), 'big'), 
                bytes.fromhex(tx.to[2:]), 
                tx.value.to_bytes(max(1, math.ceil(tx.value.bit_length() / 8)), 'big') if tx.value > 0 else b'', 
                bytes.fromhex(tx.input.to_0x_hex()[2:]), 
                bytes.fromhex(tx.sender[2:])
            ]
            return b'~'+rlp.encode(elements)
            
        elif tx_type == 2:  # EIP-1559 Transaction
            # 'to' address handling: None for contract creation, otherwise convert to bytes
            to_address_bytes = bytes.fromhex(tx['to'][2:]) if tx.get('to') else b''

            # AccessList conversion: List of [address_bytes, [storage_key_int1, ...]]
            # Input accessList: [AttributeDict({'address': '0x...', 'storageKeys': [HexBytes('0x...')]})]
            # Output RLP format: [[bytes, [int, ...]], ...]
            access_list_rlp = []
            for item in tx.get('accessList', []):
                storage_keys = [bytes.fromhex(sk[2:]) for sk in item['storageKeys']]
                access_list_rlp.append([bytes.fromhex(item['address'][2:]), storage_keys])
            
            elements = [
                tx['chainId'],
                tx['nonce'],
                tx['maxPriorityFeePerGas'],
                tx['maxFeePerGas'],
                tx['gas'],  # gasLimit
                to_address_bytes,
                tx['value'],
                tx['input'],  # data field is 'input' in web3.py structured tx
                access_list_rlp,
                tx['yParity'],
                bytes.fromhex(tx['r'].to_0x_hex()[2:]),
                bytes.fromhex(tx['s'].to_0x_hex()[2:])
            ]
            # EIP-1559 transactions are prefixed with 0x02
            raw_tx_bytes = b'\x02' + rlp.encode(elements)
            return raw_tx_bytes

        elif tx_type == 1:  # EIP-2930 Access List Transaction
            # 'to' address handling: None for contract creation, otherwise convert to bytes
            to_address_bytes = bytes.fromhex(tx['to'][2:]) if tx.get('to') else b''

            # AccessList conversion, same as EIP-1559
            access_list_rlp = []
            for item in tx.get('accessList', []):
                storage_keys = [bytes.fromhex(sk[2:]) for sk in item['storageKeys']]
                access_list_rlp.append([bytes.fromhex(item['address'][2:]), storage_keys])

            elements = [
                tx['chainId'],
                tx['nonce'],
                tx['gasPrice'],
                tx['gas'],  # gasLimit
                to_address_bytes,
                tx['value'],
                tx['input'],  # data field
                access_list_rlp,
                tx['yParity'],
                bytes.fromhex(tx['r'].to_0x_hex()[2:]),
                bytes.fromhex(tx['s'].to_0x_hex()[2:])
            ]
            # EIP-2930 transactions are prefixed with 0x01
            raw_tx_bytes = b'\x01' + rlp.encode(elements)
            return raw_tx_bytes

        elif tx_type == 0 or tx_type is None:  # Legacy Transaction (Type 0 or implicit legacy)
            # 'to' address handling: None for contract creation, otherwise convert to bytes
            to_address_bytes = bytes.fromhex(tx['to'][2:]) if tx.get('to') else b''

            elements = [
                tx['nonce'],
                tx['gasPrice'],
                tx['gas'],  # gasLimit
                to_address_bytes,
                tx['value'],
                tx['input'],  # data field
                tx['v'],
                bytes.fromhex(tx['r'].to_0x_hex()[2:]),
                bytes.fromhex(tx['s'].to_0x_hex()[2:])
            ]
            raw_tx_bytes = rlp.encode(elements)
            return raw_tx_bytes
            
        elif tx_type == 4:  # EIP-7702 Transaction
            to_address_bytes = bytes.fromhex(tx['to'][2:]) if tx.get('to') else b''
            
            # AccessList conversion
            access_list_rlp = []
            for item in tx.get('accessList', []):
                storage_keys = [bytes.fromhex(sk[2:]) for sk in item['storageKeys']]
                access_list_rlp.append([bytes.fromhex(item['address'][2:]), storage_keys])
            
            # Authorization list conversion
            # Format: [[chain_id, address, nonce, y_parity, r, s], ...]
            authorization_list_rlp = []
            for auth in tx.get('authorizationList', []):
                authorization_list_rlp.append([
                    auth['chainId'],
                    bytes.fromhex(auth['address'][2:]),
                    auth['nonce'],
                    auth['yParity'],
                    bytes.fromhex(auth['r'][2:] if isinstance(auth['r'], str) else auth['r'].to_0x_hex()[2:]),
                    bytes.fromhex(auth['s'][2:] if isinstance(auth['s'], str) else auth['s'].to_0x_hex()[2:])
                ])
            
            elements = [
                tx['chainId'],
                tx['nonce'],
                tx['maxPriorityFeePerGas'],
                tx['maxFeePerGas'],
                tx['gas'],
                to_address_bytes,
                tx['value'],
                tx['input'],
                access_list_rlp,
                authorization_list_rlp,
                tx['yParity'],
                bytes.fromhex(tx['r'].to_0x_hex()[2:]),
                bytes.fromhex(tx['s'].to_0x_hex()[2:])
            ]
            # EIP-7702 transactions are prefixed with 0x04
            raw_tx_bytes = b'\x04' + rlp.encode(elements)
            return raw_tx_bytes

        else:
            raise ValueError(f"Unsupported or unrecognized transaction type: {tx_type}\ntransaction hash{tx.hash.to_0x_hex()}")

    def get_transaction_byte_length(self, tx):
        """Get byte length of transaction"""
        return len(FeeAnalyzer.get_raw_transaction_from_structured(tx))

    def reverse_make_canonical(self, input_bytes, n=31):
        """Reverse effect of make_canonical"""
        output_bytes = bytearray()
        for i in range(len(input_bytes)):
            if i % (n + 1) != 0:
                output_bytes.extend(input_bytes[i:i+1])
        return output_bytes

    def kzg_to_versioned_hash(self, kzg_commitment):
        """Convert KZG commitment to versioned hash (version 0x01)"""
        return "0x01" + sha256(bytes.fromhex(kzg_commitment[2:])).hexdigest()[2:]

    def latest_finalized_event_block(self):
        """Find the latest L1 block with a FinalizeBatch event"""
        finalized_l1_head = -1
        to_block = self.w3.eth.block_number
        from_block = to_block - self.width

        while finalized_l1_head == -1:
            event_filter = self.rollup_contract.events.FinalizeBatch.create_filter(
                from_block=from_block, to_block=to_block
            )
            events = event_filter.get_all_entries()

            if len(events) > 0:
                finalized_l1_head = events[-1]['blockNumber']
                break

            to_block = from_block - 1
            from_block = from_block - self.width - 1

        return finalized_l1_head

    def beacon_head(self, l1_head):
        """Get beacon chain slot corresponding to L1 head"""
        latest_block_number = self.w3.eth.block_number
        url = f"{self.mainnet_url}/eth/v1/beacon/headers/head"
        headers = {'accept': 'application/json'}
        response = requests.get(url, headers=headers)
        return int(response.json()['data']['header']['message']['slot']) - (latest_block_number - l1_head)

    def get_blob_data(self, blob_hash, block_number):
        """Fetch blob data from beacon chain"""
        if blob_hash in self.indexed_blob:
            return self.indexed_blob[blob_hash]

        self.cur_slot = self.cur_slot - (self.cur_block - block_number) + 1
        self.cur_block = block_number

        found_the_blob = False
        while not found_the_blob:
            self.cur_slot -= 1
            url = f"{self.mainnet_url}/eth/v1/beacon/blob_sidecars/{self.cur_slot}"
            headers = {'accept': 'application/json'}
            response = requests.get(url, headers=headers)

            if 'data' in response.json():
                for blob in response.json()['data']:
                    hash = self.kzg_to_versioned_hash(blob['kzg_commitment'])
                    if blob_hash == hash:
                        found_the_blob = True
                    self.indexed_blob[hash] = blob['blob']

        return self.indexed_blob[blob_hash]

    def parse_batch(self, blob_hash, block_number):
        """Parse batch data from blob"""
        batch_data = self.get_blob_data(blob_hash, block_number)
        batch_data = self.reverse_make_canonical(bytearray.fromhex(batch_data[2:]), 31)

        payload_N = int.from_bytes(batch_data[1:4], 'big')
        flag = batch_data[4]
        payload = batch_data[5:5+payload_N]

        if flag == 1:
            payload = zstd.decompress(self.ZSTD_MAGIC + payload)

        initial_L2_block_number = int.from_bytes(payload[64:64+8], 'big')
        num_blocks = int.from_bytes(payload[72:72+2], 'big')

        return (initial_L2_block_number, num_blocks)

    def fetch_batch_commits(self, l1_head, beacon_head):
        """Fetch batch commit events from L1"""
        self.cur_slot = beacon_head
        self.cur_block = l1_head

        to_block = l1_head
        from_block = to_block - self.width
        batch = []

        print(f"Fetching latest batch commits from L1...")
        pbar = tqdm(total=self.batch_n, desc="Batch commits")

        while len(batch) < self.batch_n:
            section = []
            event_filter = self.rollup_contract.events.CommitBatch.create_filter(
                from_block=from_block, to_block=to_block
            )
            events = event_filter.get_all_entries()
            last_tx_hash = None

            if len(events) > 0:
                events.reverse()

            for event in events:
                batch_index = event['args']['batchIndex']
                tx_hash = event.transactionHash
                tx = self.w3.eth.get_transaction(event.transactionHash)
                receipt = self.w3.eth.get_transaction_receipt(event.transactionHash)

                if last_tx_hash == tx_hash:
                    blob_index += 1
                else:
                    last_tx_hash = tx_hash
                    blob_index = 0

                block_number = tx.blockNumber
                blob_hash = tx.blobVersionedHashes[-1-blob_index].to_0x_hex()

                commit_cost_amortized = (
                    receipt['gasUsed'] * receipt['effectiveGasPrice'] +
                    receipt['blobGasPrice'] * receipt['blobGasUsed']
                ) / len(tx.blobVersionedHashes)

                initial_L2_block_number, num_blocks = self.parse_batch(blob_hash, block_number)

                section.append([batch_index, blob_hash, initial_L2_block_number, num_blocks, commit_cost_amortized, None])

            batch = section + batch
            to_block = from_block - 1
            from_block = from_block - self.width - 1

            pbar.n = len(batch)
            pbar.refresh()

        pbar.close()
        return batch

    def fetch_batch_finalizations(self, batch_df, l1_head):
        """Fetch batch finalize events from L1"""
        to_block = l1_head
        from_block = to_block - self.width

        first_batch = 9999999999
        finalize = []

        print(f"Fetching latest batch finalizations from L1...")

        while first_batch >= batch_df.index[0]:
            section = []
            event_filter = self.rollup_contract.events.FinalizeBatch.create_filter(
                from_block=from_block, to_block=to_block
            )
            events = event_filter.get_all_entries()

            for event in events:
                batch_index = event['args']['batchIndex']
                first_batch = min(first_batch, batch_index)
                tx_hash = event.transactionHash
                receipt = self.w3.eth.get_transaction_receipt(event.transactionHash)
                finalize_cost = receipt['gasUsed'] * receipt['effectiveGasPrice']
                section.append([batch_index, finalize_cost])

            finalize = section + finalize
            to_block = from_block - 1
            from_block = from_block - self.width - 1

        return finalize

    def apply_finalize_costs(self, batch_df, finalize):
        """Apply finalization costs to batch dataframe"""
        last_finalized_batch = finalize[0][0]
        cur_index = batch_df.index[0]

        for i in range(1, len(finalize)):
            num_batches = finalize[i][0] - last_finalized_batch
            last_finalized_batch = finalize[i][0]

            while cur_index <= batch_df.index[-1]:
                if cur_index <= last_finalized_batch:
                    batch_df.loc[cur_index, 'amt_finalize_cost'] = finalize[i][1] / num_batches
                    cur_index += 1
                else:
                    break

        return batch_df

    def fetch_l2_blocks(self, first_block, last_block):
        """Fetch L2 blocks with transactions"""
        print(f"Fetching L2 transactions...")

        blocks_to_fetch = [
            block_number for block_number in range(first_block, last_block)
            if block_number not in self.indexed_block
        ]

        batch_size = 100
        for i in tqdm(range(0, len(blocks_to_fetch), batch_size), desc="L2 blocks"):
            batch_block_numbers = blocks_to_fetch[i:i + batch_size]
            batch = self.scroll_w3.batch_requests()

            for block_number in batch_block_numbers:
                batch.add(self.scroll_w3.eth.get_block(block_number, full_transactions=True))

            responses = batch.execute()

            for block_number, block_data in zip(batch_block_numbers, responses):
                self.indexed_block[block_number] = block_data

    def build_transaction_dataframe(self, first_block, last_block, batch_df):
        """Build transaction dataframe with L1 fee oracle updates"""
        print(f"Recording L1 fee oracle updates...")

        tx_df_columns = [
            'hash', 'block_number', 'size', 'payload_size',
            'compressed_payload_size', 'l1_base_fee', 'l1_blob_base_fee'
        ]

        # Find initial L1 fee oracle values
        l1_base_fee = 0
        l1_blob_base_fee = 0
        cur_block_num = first_block

        while l1_base_fee == 0:
            block = self.scroll_w3.eth.get_block(cur_block_num, full_transactions=True)
            for tx in reversed(block['transactions']):
                if (tx.to == '0x5300000000000000000000000000000000000002' and
                    tx.input.to_0x_hex()[:10] == '0x39455d3a'):
                    l1_base_fee = int.from_bytes(bytes.fromhex(tx.input.to_0x_hex()[2:])[-64:-32], 'big')
                    l1_blob_base_fee = int.from_bytes(bytes.fromhex(tx.input.to_0x_hex()[2:])[-32:], 'big')
            cur_block_num -= 1

        rows = []

        for block_number in tqdm(range(first_block, last_block), desc="Processing transactions"):
            block = self.indexed_block[block_number]
            for tx in block['transactions']:
                size = self.get_transaction_byte_length(tx)
                payload = bytes.fromhex(tx.input.to_0x_hex()[2:])
                payload_size = len(payload)
                compressed_payload_size = len(zstd.compress(payload))

                rows.append([
                    tx.hash.to_0x_hex(), block_number, size, payload_size,
                    compressed_payload_size, l1_base_fee, l1_blob_base_fee
                ])

                # Check for L1 fee oracle update
                if (tx.to == '0x5300000000000000000000000000000000000002' and
                    tx.input.to_0x_hex()[:10] == '0x39455d3a'):
                    l1_base_fee = int.from_bytes(bytes.fromhex(tx.input.to_0x_hex()[2:])[-64:-32], 'big')
                    l1_blob_base_fee = int.from_bytes(bytes.fromhex(tx.input.to_0x_hex()[2:])[-32:], 'big')

        tx_df = pd.DataFrame(rows, columns=tx_df_columns)

        # Add compression ratio
        tx_df['compression_ratio'] = tx_df.apply(
            lambda row: row['payload_size'] / row['compressed_payload_size']
            if row['compressed_payload_size'] > 0 else 999,
            axis=1
        )

        # Add batch_index
        tx_df['batch_index'] = tx_df['block_number'].apply(
            lambda block_number: batch_df.index[
                np.searchsorted(batch_df['initial_L2_block_number'], block_number, side='right') - 1
            ]
        )

        return tx_df

    def fetch_receipts(self, tx_df):
        """Fetch transaction receipts"""
        print(f"Fetching receipts...")

        hashes_to_fetch = [
            hash for hash in tx_df['hash']
            if hash not in self.tx_to_receipt
        ]

        batch_size = 100
        for i in tqdm(range(0, len(hashes_to_fetch), batch_size), desc="Receipts"):
            batch_hashes = hashes_to_fetch[i:i + batch_size]
            batch = self.scroll_w3.batch_requests()

            for hash in batch_hashes:
                batch.add(self.scroll_w3.eth.get_transaction_receipt(hash))

            responses = batch.execute()

            for hash, receipt in zip(batch_hashes, responses):
                self.tx_to_receipt[hash] = receipt

    def enrich_transaction_dataframe(self, tx_df):
        """Add receipt data to transaction dataframe"""
        tx_df['receipt'] = tx_df['hash'].apply(lambda hash: self.tx_to_receipt[hash])
        tx_df['l1fee'] = tx_df['receipt'].apply(lambda receipt: int(receipt.l1Fee, 16))
        tx_df['gasUsed'] = tx_df['receipt'].apply(lambda receipt: receipt.gasUsed)
        tx_df['effectiveGasPrice'] = tx_df['receipt'].apply(lambda receipt: receipt.effectiveGasPrice)
        tx_df['l2fee'] = tx_df['gasUsed'] * tx_df['effectiveGasPrice']
        tx_df['to'] = tx_df['receipt'].apply(lambda receipt: receipt.to)
        tx_df['block_base_fee'] = tx_df['block_number'].apply(
            lambda bn: self.indexed_block[bn].baseFeePerGas
        )

        return tx_df.astype(object)

    def likely_da_attacks(self, df):
        """Identify likely DA attack transactions"""
        airdrop = ((df['size'] > 5000) & (df['compression_ratio'] <= 1.65))
        airdrop_contract = ((df['to'].isna()) & (df['size'] > 10000) & (df['compression_ratio'] <= 2.8))
        return airdrop | airdrop_contract

    def calculate_metrics(self, tx_df, batch_df, first_block, last_block):
        """Calculate all metrics for Prometheus export"""
        metrics = {}

        # EtherFi contract addresses
        ethfi_spend = '0x7Ca0b75E67E33c0014325B739A8d019C4FE445F0'
        ethfi_swap = '0xA2aa501b19aff244D90cc15a4Cf739D2725B5729'

        # 1. All Transactions L1 fee median
        metrics['feynman_l1fee_median_usd'] = (
            tx_df['l1fee'].median() / 10**18 * self.eth_price
        )

        # 2. DA Attacks L1 fee per batch mean
        da_attack_mask = self.likely_da_attacks(tx_df)
        da_attack_txs = tx_df[da_attack_mask]
        if len(da_attack_txs) > 0:
            metrics['feynman_da_attack_l1fee_per_batch_mean_usd'] = (
                da_attack_txs.groupby('batch_index')['l1fee'].sum().mean() * 10**-18 * self.eth_price
            )
        else:
            metrics['feynman_da_attack_l1fee_per_batch_mean_usd'] = 0

        # 3. DA Attacks L1 fee per day mean
        duration = (
            self.indexed_block[last_block-1]['timestamp'] -
            self.indexed_block[first_block]['timestamp']
        ) / 60 / 60 / 24

        if len(da_attack_txs) > 0:
            metrics['feynman_da_attack_l1fee_per_day_mean_usd'] = (
                da_attack_txs['l1fee'].sum() / duration * 10**-18 * self.eth_price
            )
        else:
            metrics['feynman_da_attack_l1fee_per_day_mean_usd'] = 0

        # 4. EtherFi Spends L1 fee median
        ethfi_spend_txs = tx_df[tx_df['to'] == ethfi_spend]
        if len(ethfi_spend_txs) > 0:
            metrics['feynman_ethfi_spend_l1fee_median_usd'] = (
                ethfi_spend_txs['l1fee'].median() / 10**18 * self.eth_price
            )
        else:
            metrics['feynman_ethfi_spend_l1fee_median_usd'] = 0

        # 5. EtherFi Swaps L1 fee median
        ethfi_swap_txs = tx_df[tx_df['to'] == ethfi_swap]
        if len(ethfi_swap_txs) > 0:
            metrics['feynman_ethfi_swap_l1fee_median_usd'] = (
                ethfi_swap_txs['l1fee'].median() / 10**18 * self.eth_price
            )
        else:
            metrics['feynman_ethfi_swap_l1fee_median_usd'] = 0

        # 6. Batch L1 fee profit/loss mean
        batch_df['cost'] = batch_df['amt_commit_cost'] + batch_df['amt_finalize_cost']
        l1fee_mismatch = (
            tx_df.groupby('batch_index')['l1fee'].sum() - batch_df['cost']
        ).mean() * self.eth_price / 10**18

        metrics['feynman_batch_l1fee_mismatch_mean_usd'] = l1fee_mismatch

        # 7. High paying percentage
        high_paying_pct = (
            len(tx_df[tx_df['effectiveGasPrice'] >= tx_df['block_base_fee'] * 2]) / len(tx_df) * 100
        )
        metrics['high_paying_tx_percentage'] = high_paying_pct

        # 8. Average compression ratio
        valid_compression = tx_df[tx_df['payload_size'] > 0]
        metrics['avg_compression_ratio'] = valid_compression['compression_ratio'].mean()

        return metrics

    def run_analysis(self):
        """Run complete fee analysis and return metrics"""
        print("Starting fee analysis...")

        # 1. Find latest finalized L1 block
        l1_head = self.latest_finalized_event_block()
        beacon_head = self.beacon_head(l1_head)
        print(f"L1 head: {l1_head}, Beacon head: {beacon_head}")

        # 2. Fetch batch commits
        batch_data = self.fetch_batch_commits(l1_head, beacon_head)

        # 3. Create batch dataframe
        column_names = ['index', 'versioned_hash', 'initial_L2_block_number', 'num_blocks', 'amt_commit_cost', 'amt_finalize_cost']
        batch_df = pd.DataFrame(batch_data, columns=column_names).astype(object)
        batch_df = batch_df.set_index('index').sort_index()

        # 4. Fetch batch finalizations
        finalize = self.fetch_batch_finalizations(batch_df, l1_head)

        # 5. Apply finalization costs
        batch_df = self.apply_finalize_costs(batch_df, finalize)

        # 6. Drop non-finalized batches
        batch_df = batch_df.dropna(subset=['amt_finalize_cost'])

        # 7. Get L2 block range
        first_block = batch_df.iloc[0]['initial_L2_block_number']
        last_block = batch_df.iloc[-1]['initial_L2_block_number'] + batch_df.iloc[-1]['num_blocks']

        # 8. Fetch L2 blocks
        self.fetch_l2_blocks(first_block, last_block)

        # 9. Build transaction dataframe
        tx_df = self.build_transaction_dataframe(first_block, last_block, batch_df)

        # 10. Fetch receipts
        self.fetch_receipts(tx_df)

        # 11. Enrich transaction dataframe
        tx_df = self.enrich_transaction_dataframe(tx_df)

        # 12. Calculate metrics
        metrics = self.calculate_metrics(tx_df, batch_df, first_block, last_block)

        print("Analysis complete!")
        return metrics
