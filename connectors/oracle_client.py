import time
from web3 import Web3
from loguru import logger
from config import settings

class OracleClient:
    """Fetcher for Chainlink Price Feeds on Polygon."""
    
    def __init__(self):
        # We need a Polygon RPC. We can repurpose settings or use a public one.
        # For reliability, we'll try to find an RPC from settings or environment.
        self.rpc_url = "https://1rpc.io/matic" # Default fail-safe
        self.w3 = Web3(Web3.HTTPProvider(self.rpc_url))
        
        self.feed_address = Web3.to_checksum_address(settings.CHAINLINK_BTC_USD_FEED)
        
        # Minimum Aggregator Interface for latestRoundData
        self.abi = [
            {
                "inputs": [],
                "name": "latestRoundData",
                "outputs": [
                    {"internalType": "uint80", "name": "roundId", "type": "uint80"},
                    {"internalType": "int256", "name": "answer", "type": "int256"},
                    {"internalType": "uint256", "name": "startedAt", "type": "uint256"},
                    {"internalType": "uint256", "name": "updatedAt", "type": "uint256"},
                    {"internalType": "uint80", "name": "answeredInRound", "type": "uint80"},
                ],
                "stateMutability": "view",
                "type": "function",
            },
            {
                "inputs": [],
                "name": "decimals",
                "outputs": [{"internalType": "uint8", "name": "", "type": "uint8"}],
                "stateMutability": "view",
                "type": "function",
            }
        ]
        
        self.contract = self.w3.eth.contract(address=self.feed_address, abi=self.abi)
        
        # Simple caching to avoid RPC spam
        self._last_price = 0.0
        self._last_update_ts = 0.0
        self._cache_ttl = 1.0 # 1 second cache
        self._decimals = None

    def get_decimals(self):
        if self._decimals is None:
            try:
                self._decimals = self.contract.functions.decimals().call()
            except Exception as e:
                logger.error(f"Oracle decimals error: {e}")
                self._decimals = 8 # BTC/USD usually has 8 decimals
        return self._decimals

    def get_latest_btc_price(self) -> float:
        """Fetch latest price from Chainlink BTC/USD feed."""
        now = time.time()
        if now - self._last_update_ts < self._cache_ttl:
            return self._last_price
            
        try:
            # latestRoundData return value: (roundId, answer, startedAt, updatedAt, answeredInRound)
            _, answer, _, updated_at, _ = self.contract.functions.latestRoundData().call()
            
            # Check for stale data (Poly market high frequency needs fresh oracles)
            age = now - updated_at
            if age > 3600: # 1 hour is very stale for BTC
                 logger.warning(f"Oracle data is STALE: {age/60:.1f} mins old")
            
            decimals = self.get_decimals()
            price = float(answer) / (10 ** decimals)
            
            self._last_price = price
            self._last_update_ts = now
            return price
            
        except Exception as e:
            logger.warning(f"oracle_client: Oracle unavailable ({type(e).__name__}), using cached ${self._last_price:,.2f}")
            return self._last_price # Return cached if failed

# Singleton instance
oracle_client = OracleClient()
