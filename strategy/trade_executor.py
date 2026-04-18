"""
Trade executor for Penny Sniping strategy.

Buys winning token (YES or NO) on Polymarket CLOB via py_clob_client.
No hedge — pure directional buy. Payout = $1.00 at expiry if correct.
"""

import time
from datetime import datetime, timezone
from loguru import logger
from config import settings
from storage.database import get_session
from storage.five_min_models import FiveMinTrade
import random
import asyncio
from eth_utils import keccak
from poly_eip712_structs import Address, EIP712Struct, Uint, make_domain
from decimal import Decimal, ROUND_DOWN


class TradeExecutor:
    """Executes penny snipe trades on Polymarket CLOB."""

    def __init__(self, binance_connector=None, notifier=None):
        self.notifier = notifier
        self.nonce_lock = asyncio.Lock()
        self._clob_client = None  # lazy init

    def _format_error(self, e: Exception) -> str:
        """Translate technical API/Web3 errors into human-readable Russian."""
        err_msg = str(e).lower()
        
        if "no orders found to match" in err_msg:
            return f"В стакане пусто (или цена ушла выше лимита {settings.MAX_BUY_PRICE})"
        if "insufficient balance" in err_msg or "balance too low" in err_msg:
            return "Недостаточно USDC на балансе"
        if "order too small" in err_msg:
            return "Сумма ордера слишком мала"
        if "slippage" in err_msg or "price moved" in err_msg:
            return "Цена изменилась слишком быстро (Slippage)"
        if "502" in err_msg or "504" in err_msg or "bad gateway" in err_msg:
            return "Биржа Polymarket временно недоступна (502/504)"
        if "revert" in err_msg:
             if "FixedProductMarketMaker" in err_msg or "redeem" in err_msg:
                 return "Блокчейн еще не подтвердил результат. Повторю автоматически через 5 мин."
             return "Ошибка блокчейна (Revert)"
        if "timeout" in err_msg:
            return "Превышено время ожидания ответа от биржи"
            
        # Fallback to a cleaner version of the raw error
        raw_err = str(getattr(e, 'error_message', e))
        return f"Ошибка биржи: {raw_err[:100]}"

    def _get_clob_client(self):
        """Lazy-initialize ClobClient (only when real trading)."""
        if self._clob_client is not None:
            return self._clob_client

        try:
            from connectors.dns_patch import create_clob_client
            self._clob_client = create_clob_client()
            logger.info(f"ClobClient initialized, address: {self._clob_client.get_address()}")
            return self._clob_client
        except Exception as e:
            logger.error(f"Failed to init ClobClient: {e}")
            return None

    async def execute_trade(
        self, signal: dict, alert_id: int, usdt_amount: float = None,
        leverage: int = None,
    ) -> dict:
        """Execute a market buy order on Polymarket CLOB.

        Returns result dict: {trade_id, status, requested, filled, price, error}
        """
        if usdt_amount is None:
            usdt_amount = settings.FIXED_POSITION_SIZE_USD

        asset = signal["asset"]
        buy_price = signal.get("buy_price", 0)
        limit_price = signal.get("limit_price", buy_price)
        requested_amount = usdt_amount
        t0 = time.time()

        # Determine which token to buy
        poly_side = "YES" if signal["direction"] == "buy_yes" else "NO"
        token_id = signal.get("yes_token") if poly_side == "YES" else signal.get("no_token")

        if not token_id:
            logger.error(f"No token_id for {asset} {poly_side} — cannot execute")
            return None

        # Resolve deferred depth info from signal_calculator
        depth_info = signal.get("depth_info")
        if depth_info == "deferred" and token_id and usdt_amount is not None:
            from connectors.polymarket import get_ask_vwap
            try:
                resolved_depth = await get_ask_vwap(token_id, usdt_amount, detail=True)
                if isinstance(resolved_depth, dict):
                    limit_price = resolved_depth["worst_price"]
                    logger.info(f"Resolved deferred depth info limit_price={limit_price:.4f}")
            except Exception as e:
                logger.error(f"Failed to resolve deferred depth info: {e}")

        # Sweep Mode: Override limit price to MAX_BUY_PRICE to guarantee fill up to budget.
        # This acts as a protected Market Order using IOC.
        execution_limit = settings.MAX_BUY_PRICE
        poly_avg_price = execution_limit
        poly_quantity = usdt_amount / execution_limit if execution_limit > 0 else 0

        if not settings.FIVE_MIN_REAL_TRADING:
            logger.info(
                f"[DRY RUN] Polymarket: SWEEP {poly_side} {asset} "
                f"up to qty={poly_quantity:.2f} @ limit ${execution_limit:.4f} "
                f"(max spend ${usdt_amount:.2f})"
            )
            poly_fill_time_ms = 50
        else:
            client = self._get_clob_client()
            if not client:
                logger.error("ClobClient not available — cannot execute real trade")
                return None
            try:
                from py_clob_client.clob_types import OrderArgs, OrderType, CreateOrderOptions, SignedOrder as LibSignedOrder
                from py_order_utils.model.order import Order as LibOrder
                from eth_account import Account
                from poly_eip712_structs import make_domain
                from eth_utils import keccak
                
                # 1. Prepare Order Arguments
                side = "BUY"
                nonce_val = int(time.time() * 1000) 
                
                order_args = OrderArgs(
                    token_id=token_id,
                    price=float(execution_limit),
                    size=float(poly_quantity),
                    side=side,
                )

                logger.info(
                    f"Placing SWEEP order: {side} {asset} "
                    f"token={token_id[:20]}... shares={order_args.size:.6f} "
                    f"limit={execution_limit:.4f} nonce={nonce_val} (Type: IOC)"
                )

                # RE-SIGN PREP: Determine Neg Risk state from pre-cached signal data
                is_neg_risk = signal.get("is_neg_risk", False)
                
                STANDARD_EXCHANGE = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
                NEG_RISK_EXCHANGE = "0xC5d563A36AE78145C45a50134d48A1215220f80a"
                exchange_addr = NEG_RISK_EXCHANGE if is_neg_risk else STANDARD_EXCHANGE
                
                
                # 3. Create library-generated order (for correct amount computation only)
                try:
                    for attr in ['builder', '_builder', 'order_builder', '_order_builder']:
                        if hasattr(client, attr):
                            b = getattr(client, attr)
                            b.funder = client.get_address()
                            b.sig_type = 0  # EOA
                            break
                    signed_order = client.create_order(order_args)
                except Exception as ce:
                    logger.error(f"Library order creation failed: {ce}")
                    raise ce

                # 4. Apply surgical rounding BEFORE signing
                PRECISION_UNIT = 10000  # 2 decimals for 1e6 units
                lo = signed_order.order
                rounded_maker = (int(lo['makerAmount']) // PRECISION_UNIT) * PRECISION_UNIT
                rounded_taker = (int(lo['takerAmount']) // PRECISION_UNIT) * PRECISION_UNIT

                if rounded_maker == 0 or rounded_taker == 0:
                    logger.error(f"Rounding killed amounts: maker={lo['makerAmount']}→{rounded_maker}, taker={lo['takerAmount']}→{rounded_taker}")
                    raise ValueError("Order amounts too small after rounding")

                # BUY order: maker/taker must NOT exceed execution_limit.
                # Floor-rounding taker reduces shares → raises effective price above limit → rejected.
                # Fix: increment taker until ratio <= limit.
                while rounded_taker > 0 and (rounded_maker / rounded_taker) > execution_limit + 1e-9:
                    logger.debug(f"[AMOUNT FIX] Price ratio {rounded_maker/rounded_taker:.6f} > limit {execution_limit}, bumping taker {rounded_taker}→{rounded_taker+PRECISION_UNIT}")
                    rounded_taker += PRECISION_UNIT

                logger.debug(f"Amounts: maker={lo['makerAmount']}→{rounded_maker}, taker={lo['takerAmount']}→{rounded_taker} (eff_price={rounded_maker/rounded_taker:.6f})")

                # 5. Build EOA-Solo order with rounded amounts + manual signature
                eoa_addr = client.get_address()
                order_obj = LibOrder(
                    salt=int(lo['salt']),
                    maker=eoa_addr,
                    signer=eoa_addr,
                    taker=lo['taker'],
                    tokenId=int(lo['tokenId']),
                    makerAmount=rounded_maker,
                    takerAmount=rounded_taker,
                    expiration=int(lo['expiration']),
                    nonce=int(lo['nonce']),
                    feeRateBps=int(lo['feeRateBps']),
                    side=int(lo['side']),
                    signatureType=0  # EOA
                )
                
                dom = make_domain(name="Polymarket CTF Exchange", version="1", chainId=str(137), verifyingContract=exchange_addr)
                sh = keccak(order_obj.signable_bytes(domain=dom))
                pk = settings.POLYMARKET_KEY
                if not pk.startswith("0x"): pk = "0x" + pk
                sm = Account._sign_hash(sh, pk)
                manual_signature = "0x" + sm.signature.hex()
                if len(manual_signature) > 132:
                    manual_signature = manual_signature[:132]
                
                final_order = LibSignedOrder(order=order_obj, signature=manual_signature)
                
                # 6. Single-shot post using IOC/FAK (Sweep)
                try:
                    order_response = client.post_order(final_order, OrderType.FAK)
                    logger.info(f"✅ Order SWEEP EXECUTED [FAK]: {order_response}")
                except Exception as e:
                    err_str = self._format_error(e)
                    logger.error(f"Order SWEEP REJECTED: {err_str}")
                    
                    # Distinguish liquidity rejection from real error
                    if "ликвидности" in err_str:
                        return {
                            "trade_id": None, "status": "rejected", "error": err_str,
                            "requested": requested_amount, "filled": 0, "price": execution_limit
                        }
                    raise e

                poly_fill_time_ms = int((time.time() - t0) * 1000)

                if not order_response or order_response.get("status") in ["error", "canceled"]:
                    error_msg = order_response.get("errorMsg", "Unknown error") if order_response else "No response"
                    if order_response and order_response.get("status") == "canceled" and order_response.get("takingAmount") == "0":
                         return {
                            "trade_id": None, "status": "rejected", "error": "Не хватило ликвидности",
                            "requested": requested_amount, "filled": 0, "price": execution_limit
                        }
                    
                    human_err = self._format_error(Exception(error_msg))
                    logger.error(f"Order SWEEP FAILED/IOC CANCELED: {human_err}")
                    return {
                        "trade_id": None, "status": "error", "error": human_err,
                        "requested": requested_amount, "filled": 0, "price": execution_limit
                    }

                logger.info(f"Order SWEEP ACCEPTED: {order_response}")

                # Extract EXACT partial fill amounts from response
                try:
                    if order_response.get("takingAmount") and order_response.get("makingAmount"):
                        real_shares = float(order_response["takingAmount"])
                        real_usdt = float(order_response["makingAmount"])
                        if real_shares > 0 and real_usdt > 0:
                            poly_quantity = real_shares
                            usdt_amount = real_usdt  # Actively update spent budget
                            poly_avg_price = real_usdt / real_shares
                            logger.info(f"IOC Partial Fill Executed: Got {real_shares:.4f} shares for ${real_usdt:.2f} (Avg: {poly_avg_price:.4f})")
                except Exception as e:
                    logger.warning(f"Could not parse IOC real amounts from response, using defaults. {e}")

            except Exception as e:
                err_str = self._format_error(e)
                logger.error(f"Order execution failed: {err_str}")
                # We only send error alerts for REAL errors, not liquidity rejects
                return {
                    "trade_id": None, "status": "error", "error": err_str,
                    "requested": requested_amount, "filled": 0, "price": execution_limit
                }

        # --- CALCULATE FEE ---
        fee_pct = 0.25 * poly_avg_price * (1.0 - poly_avg_price) * 100
        poly_commission = (1.0 - poly_avg_price) * usdt_amount * (fee_pct / 100)

        elapsed_ms = int((time.time() - t0) * 1000)

        # --- SAVE TO DB ---
        session = get_session(settings.DB_PATH)
        try:
            trade = FiveMinTrade(
                alert_id=alert_id,
                asset=asset,
                market_id=signal.get("market_id", ""),
                poly_side=poly_side,
                poly_quantity=poly_quantity,
                poly_avg_price=poly_avg_price,
                poly_commission=poly_commission,
                poly_fill_time_ms=poly_fill_time_ms,
                # No Binance hedge for penny sniping
                binance_side=None,
                binance_quantity=None,
                binance_entry_price=None,
                binance_commission=None,
                binance_leverage=None,
                entry_number=1,
                status="open",
                condition_id=signal.get("market_id", ""),
            )
            session.add(trade)
            session.commit()
            trade_id = trade.id
            # Build status
            status = "full"
            if abs(usdt_amount - requested_amount) > 0.1:
                status = "partial"

            return {
                "trade_id": trade_id,
                "status": status,
                "requested": requested_amount,
                "filled": usdt_amount,
                "price": poly_avg_price,
                "error": None
            }
        except Exception as e:
            logger.error(f"Trade save error: {e}")
            session.rollback()
            return {
                "trade_id": None, "status": "error", "error": f"DB Save Error: {e}",
                "requested": requested_amount, "filled": usdt_amount, "price": poly_avg_price
            }
        finally:
            session.close()

    async def get_balance(self) -> float | None:
        """Get USDC balance on Polymarket (checks both wallet and internal exchange account)."""
        client = self._get_clob_client()
        if not client:
            return None

        # Address to check: prefer funder (proxy) if configured
        check_addr = settings.POLYMARKET_FUNDER or client.get_address()
        logger.debug(f"Checking Polymarket balance for: {check_addr}")

        on_chain_balance = 0.0
        try:
            from py_clob_client import BalanceAllowanceParams, AssetType
            # Use real signature type if proxy, otherwise public check (-1)
            sig_type = settings.POLYMARKET_SIGNATURE_TYPE if settings.POLYMARKET_FUNDER else -1
            
            params = BalanceAllowanceParams(
                asset_type=AssetType.COLLATERAL,
                signature_type=sig_type,
            )
            result = client.get_balance_allowance(params)
            logger.debug(f"RAW BALANCE RESPONSE: {result}")

            # Extraction logic: handle different response structures
            raw_val = "0"
            if isinstance(result, dict):
                # 1. Direct 'balance' field
                if result.get("balance"):
                    raw_val = result["balance"]
                # 2. 'balances' dictionary
                elif "balances" in result and isinstance(result["balances"], dict):
                    balances = result["balances"]
                    # Try 'USDC' key first, then sum all if it looks like a flat dict of amounts
                    if "USDC" in balances:
                        raw_val = balances["USDC"]
                    else:
                        try:
                            # Sum all values if they are numeric
                            raw_val = sum(float(v) for v in balances.values() if str(v).replace('.','',1).isdigit())
                        except Exception:
                            raw_val = "0"
            
            on_chain_balance = float(raw_val) / 1e6
            
            if on_chain_balance > 0.01:
                return on_chain_balance
        except Exception as e:
            logger.debug(f"On-chain balance check failed: {e}")

        # Fallback: check Gamma API for internal deposited funds (Exchange Balance)
        try:
            import httpx
            url = f"https://gamma-api.polymarket.com/balance?address={check_addr}"
            async with httpx.AsyncClient(timeout=10.0) as h:
                r = await h.get(url)
                if r.status_code == 200:
                    data = r.json()
                    logger.debug(f"Gamma API response: {data}")
                    if isinstance(data, dict):
                        internal_balance = float(data.get("balance", 0)) / 1e6
                        return max(on_chain_balance, internal_balance)
                    elif isinstance(data, list) and len(data) > 0:
                        internal_balance = float(data[0].get("balance", 0)) / 1e6
                        return max(on_chain_balance, internal_balance)
        except Exception as e:
            logger.debug(f"Gamma API balance check fallback failed: {e}")

        return on_chain_balance

    async def derive_and_save_api_keys(self):
        """Derive API keys from private key and save to .env.

        Call once to set up API credentials.
        """
        try:
            from connectors.dns_patch import patch_clob_client
            from py_clob_client import ClobClient
            from py_clob_client.constants import POLYGON

            patch_clob_client()

            client = ClobClient(
                host="https://clob.polymarket.com",
                chain_id=POLYGON,
                key=settings.POLYMARKET_KEY,
            )

            creds = client.derive_api_key()
            logger.info(f"Derived API key: {creds.api_key[:8]}...")

            return {
                "api_key": creds.api_key,
                "api_secret": creds.api_secret,
                "api_passphrase": creds.api_passphrase,
            }
        except Exception as e:
            logger.error(f"API key derivation failed: {e}")
            return None

    # ── On-Chain: Redeem & Withdraw ──

    def _get_web3(self):
        """Get a web3 instance connected to Polygon."""
        from web3 import Web3
        rpc_urls = [
            "https://polygon-rpc.com",
            "https://rpc-mainnet.matic.quiknode.pro",
            "https://polygon-mainnet.blastapi.io/5f7d2a42-a030-4f13-b22a-7381ee1b881c",
        ]
        for url in rpc_urls:
            try:
                w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 10}))
                if w3.is_connected():
                    return w3
            except Exception:
                continue
        return None

    async def redeem_winning_position(self, market_id: str) -> bool:
        """
        Redeem winning conditional tokens for a resolved market.
        Returns True if successful, False otherwise.
        ALL blockchain work runs in a background thread to avoid freezing the event loop.
        """
        try:
            import httpx
            
            # 1. Get market data from Gamma to find conditionId (async — OK on main loop)
            condition_id = None
            if market_id.startswith("0x") and len(market_id) >= 42:
                condition_id = market_id
                logger.info(f"Redeem: Using direct conditionId {condition_id[:16]}...")
            else:
                url = f"https://gamma-api.polymarket.com/markets/{market_id}"
                async with httpx.AsyncClient(timeout=10.0) as h:
                    r = await h.get(url)
                    if r.status_code != 200:
                        logger.error(f"Redeem: Gamma API returned {r.status_code} for market {market_id}")
                        return False
                    market_data = r.json()
                condition_id = market_data.get("conditionId")
                if not condition_id:
                    logger.error(f"Redeem: No conditionId found for market {market_id}")
                    return False
                logger.info(f"Redeem: market={market_id}, conditionId={condition_id[:16]}...")
            
            # 2. ALL Web3 work in background thread (connect + build + sign + send + wait)
            _condition_id = condition_id  # capture for closure
            
            def _do_redeem_full():
                """Sync helper: entire blockchain interaction in one thread."""
                # Connect to Polygon RPC
                w3 = self._get_web3()
                if not w3:
                    raise ConnectionError("Could not connect to Polygon RPC")
                
                pk = settings.POLYMARKET_KEY
                if not pk.startswith("0x"):
                    pk = "0x" + pk
                account = w3.eth.account.from_key(pk)
                
                # ConditionalTokens contract
                CT_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
                USDC_E = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
                
                CT_ABI = [{
                    "inputs": [
                        {"name": "collateralToken", "type": "address"},
                        {"name": "parentCollectionId", "type": "bytes32"},
                        {"name": "conditionId", "type": "bytes32"},
                        {"name": "indexSets", "type": "uint256[]"}
                    ],
                    "name": "redeemPositions",
                    "outputs": [],
                    "stateMutability": "nonpayable",
                    "type": "function"
                }]
                
                ct = w3.eth.contract(address=w3.to_checksum_address(CT_ADDRESS), abi=CT_ABI)
                
                parent_collection_id = b'\x00' * 32
                condition_id_bytes = bytes.fromhex(_condition_id.replace("0x", ""))
                index_sets = [1, 2]
                
                tx = ct.functions.redeemPositions(
                    w3.to_checksum_address(USDC_E),
                    parent_collection_id,
                    condition_id_bytes,
                    index_sets,
                ).build_transaction({
                    "from": account.address,
                    "nonce": w3.eth.get_transaction_count(account.address),
                    "gas": 300000,
                    "gasPrice": w3.eth.gas_price,
                    "chainId": 137,
                })
                
                signed = account.sign_transaction(tx)
                tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
                receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
                return receipt, tx_hash

            logger.info(f"Redeem: Starting blockchain thread for {market_id}...")
            receipt, tx_hash = await asyncio.to_thread(_do_redeem_full)

            if receipt.status == 1:
                # Decode payout from PayoutRedemption event emitted by ConditionalTokens contract.
                # This is the ONLY reliable success signal — CLOB balance comparison fails because:
                #   1. Other concurrent trades can change balance between before/after checks
                #   2. Polygon USDC transfer and CLOB balance sync are not instantaneous
                #   3. If a prior tx already redeemed the tokens, payout=0 but we should still
                #      return True (tokens are gone = already redeemed successfully)
                payout_usdc = 0
                CT_ADDRESS_lower = "0x4d97dcd97ec945f40cf65f87097ace5ea0476045"
                for log in receipt.logs:
                    if log.address.lower() == CT_ADDRESS_lower:
                        raw = bytes(log.data)
                        if len(raw) >= 96:
                            chunks = [raw[i:i+32] for i in range(0, len(raw), 32)]
                            # PayoutRedemption layout: conditionId(32) | indexSets_offset(32) | payout(32) | ...
                            candidate = int.from_bytes(chunks[2], "big")
                            if candidate > payout_usdc:
                                payout_usdc = candidate

                payout_usd = payout_usdc / 1_000_000

                if payout_usd > 0.001:
                    logger.info(f"✅ Redeem WIN for market {market_id}, +${payout_usd:.4f}, tx: {tx_hash.hex()}")
                    return True
                else:
                    # payout=0 means tokens were already redeemed by a prior transaction.
                    # This is NOT a loss — the money is already in the wallet.
                    # Return True so the monitor stops retrying and closes the trade.
                    logger.info(
                        f"✅ Redeem already done for market {market_id} "
                        f"(payout=0 — tokens redeemed in prior tx), tx: {tx_hash.hex()}"
                    )
                    return True
            else:
                logger.error(f"❌ Redeem FAILED (reverted) for market {market_id}")
                return False
                
        except Exception as e:
            human_err = self._format_error(e)
            logger.error(f"Redeem error for market {market_id}: {human_err}")
            return False


    async def withdraw_funds(self, target_address: str, amount_usd: float = None) -> dict:
        """
        Withdraw all available USDC.e to a target Polygon address.
        ALL blockchain work runs in a background thread.
        """
        _target = target_address
        _amount_usd = amount_usd

        def _do_withdraw_full():
            """Sync helper: entire withdrawal in one thread."""
            w3 = self._get_web3()
            if not w3:
                return {"success": False, "error": "Cannot connect to Polygon RPC"}

            pk = settings.POLYMARKET_KEY
            if not pk.startswith("0x"):
                pk = "0x" + pk
            account = w3.eth.account.from_key(pk)

            USDC_E = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
            ERC20_ABI = [
                {
                    "inputs": [{"name": "_to", "type": "address"}, {"name": "_value", "type": "uint256"}],
                    "name": "transfer",
                    "outputs": [{"name": "", "type": "bool"}],
                    "stateMutability": "nonpayable",
                    "type": "function"
                },
                {
                    "inputs": [{"name": "_owner", "type": "address"}],
                    "name": "balanceOf",
                    "outputs": [{"name": "balance", "type": "uint256"}],
                    "stateMutability": "view",
                    "type": "function"
                }
            ]

            usdc = w3.eth.contract(address=w3.to_checksum_address(USDC_E), abi=ERC20_ABI)
            balance = usdc.functions.balanceOf(account.address).call()

            if balance == 0:
                return {"success": False, "error": "Zero USDC.e balance"}

            full_balance_usd = balance / 1e6

            if _amount_usd is not None and _amount_usd > 0:
                withdraw_raw = int(_amount_usd * 1e6)
                if withdraw_raw > balance:
                    return {"success": False, "error": f"Insufficient balance. Available: ${full_balance_usd:.2f}"}
                actual_withdraw_usd = _amount_usd
            else:
                withdraw_raw = balance
                actual_withdraw_usd = full_balance_usd

            logger.info(f"Withdraw: {actual_withdraw_usd:.2f} USDC.e → {_target}")

            tx = usdc.functions.transfer(
                w3.to_checksum_address(_target),
                int(withdraw_raw)
            ).build_transaction({
                "from": account.address,
                "nonce": w3.eth.get_transaction_count(account.address),
                "gas": 100000,
                "gasPrice": w3.eth.gas_price,
                "chainId": 137,
            })

            signed = account.sign_transaction(tx)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)

            if receipt.status == 1:
                logger.info(f"✅ Withdraw SUCCESS: {actual_withdraw_usd:.2f} USDC.e → {_target}")
                return {"success": True, "amount": actual_withdraw_usd, "tx_hash": tx_hash.hex()}
            else:
                return {"success": False, "error": "Transaction reverted"}

        try:
            return await asyncio.to_thread(_do_withdraw_full)
        except Exception as e:
            logger.error(f"Withdraw error: {e}")
            return {"success": False, "error": str(e)}

