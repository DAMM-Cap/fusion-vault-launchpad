"""Mainnet-fork rehearsal of UniversalTokenSwapperWithVerificationFuse.enter.

Not part of the default suite (CI has no archive RPC). Run:

    VERIFICATION_SWAPPER_FORK=1 ETH_RPC_URL=<mainnet archive rpc> \\
        python -m pytest tests/test_verification_swapper_fork.py -s

What it proves, against a vault cloned from the production factory on an
anvil fork of mainnet:

- the live bytecode still has selector 0x44ce06fa and not the plain swapper
  enter selectors (the unit-test citation, re-checked);
- market 1202 selector substrates granted through the existing encoder let
  the fuse execute a real WETH -> wstETH swap on Uniswap V3 0.01%
  (SwapRouter02), with tokenOut paid to the fuse's EXECUTOR;
- a route whose output is 90% of that swap reverts
  UniversalTokenSwapperFuseSlippageFail (the immutable 2% cap);
- calldata built with the plain LEGACY enter ABI reverts.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest
from eth_abi import decode, encode
from eth_utils import function_signature_to_4byte_selector as sel
from web3 import Web3

pytestmark = pytest.mark.skipif(
    os.environ.get("VERIFICATION_SWAPPER_FORK") != "1",
    reason="set VERIFICATION_SWAPPER_FORK=1 and ETH_RPC_URL to rehearse on a mainnet anvil fork",
)

ROOT = Path(__file__).resolve().parent.parent
# Anvil default account #0. Public test key, fork only.
ANVIL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
ANVIL_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"

# Uniswap V3, checked 2026-12-05: fee-100 pool of WETH/wstETH is the deep one,
# and SwapRouter02's exactInputSingle has no deadline argument.
UNI_V3_FACTORY = "0x1F98431c8aD98523631AE4a59f267346ea31F984"
SWAP_ROUTER_02 = "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45"
POOL_FEE = 100
WETH_WSTETH_POOL = "0x109830a1AAaD605BbF02a9dFA7B0B92EC2FB7dAa"
EXACT_INPUT_SINGLE = "exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))"
APPROVE = "approve(address,uint256)"
SLIPPAGE_FAIL = bytes.fromhex("da648573")
LEGACY_ENTER = "enter((address,address,uint256,(address[],bytes[])))"
SWAP_AMOUNT = 10**17  # 0.1 WETH; the 0.01% pool clears this inside the 2% cap
DEPOSIT = 10**18

HELPER_SOURCE = """\
// SPDX-License-Identifier: MIT
pragma solidity 0.8.25;

interface IERC20 {
    function transferFrom(address from, address to, uint256 amount) external returns (bool);
    function approve(address spender, uint256 amount) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
    function transfer(address to, uint256 amount) external returns (bool);
}

interface ISwapRouter02 {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint24 fee;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }
    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256);
}

/// Keeps 10% of a real Uniswap V3 swap so the fuse's 2% USD cap fails.
contract HalfOutput {
    function haircut(address router, address tokenIn, address tokenOut, uint24 fee, uint256 amountIn) external {
        IERC20(tokenIn).transferFrom(msg.sender, address(this), amountIn);
        IERC20(tokenIn).approve(router, amountIn);
        ISwapRouter02(router).exactInputSingle(ISwapRouter02.ExactInputSingleParams({
            tokenIn: tokenIn,
            tokenOut: tokenOut,
            fee: fee,
            recipient: address(this),
            amountIn: amountIn,
            amountOutMinimum: 0,
            sqrtPriceLimitX96: 0
        }));
        uint256 got = IERC20(tokenOut).balanceOf(address(this));
        IERC20(tokenOut).transfer(msg.sender, got * 90 / 100);
    }
}
"""


def _require_env() -> str:
    rpc = os.environ.get("ETH_RPC_URL", "").strip()
    if not rpc:
        pytest.fail("VERIFICATION_SWAPPER_FORK=1 but ETH_RPC_URL is unset")
    return rpc


def _anvil() -> str:
    for candidate in (os.environ.get("ANVIL"), str(Path.home() / ".foundry/bin/anvil"), "anvil"):
        if candidate and Path(candidate).exists():
            return candidate
    found = shutil_which("anvil")
    if found:
        return found
    pytest.fail("anvil is not on PATH (install Foundry, or set ANVIL)")


def shutil_which(name: str) -> str | None:
    import shutil
    return shutil.which(name)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_rpc(url: str, timeout_s: float = 60) -> None:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}).encode()
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            urllib.request.urlopen(
                urllib.request.Request(url, body, {"content-type": "application/json"}), timeout=3
            ).read()
            return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"anvil fork at {url} did not start")


def _call(w3, to: str, signature: str, args: list | None = None, output: list[str] | None = None):
    data = sel(signature)
    if args:
        types = signature[signature.find("(") + 1:signature.rfind(")")].split(",")
        data += encode(types, args)
    raw = w3.eth.call({"to": Web3.to_checksum_address(to), "data": data})
    if not output:
        return raw
    decoded = decode(output, bytes(raw))
    return decoded[0] if len(decoded) == 1 else decoded


def _compile_helper() -> str:
    solc = shutil_which("solc")
    if not solc:
        pytest.fail("solc is not on PATH; the cap-breach helper is compiled at test time")
    directory = Path(tempfile.mkdtemp(prefix="vs-helper-"))
    path = directory / "HalfOutput.sol"
    path.write_text(HELPER_SOURCE)
    proc = subprocess.run(
        [solc, "--bin-runtime", "--optimize", str(path)],
        check=False, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        pytest.fail(f"solc failed:\n{proc.stderr}")
    lines = proc.stdout.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("Binary of the runtime part"):
            return lines[i + 1].strip()
    pytest.fail(f"solc produced no runtime binary:\n{proc.stdout}")


def _revert_bytes(exc: BaseException) -> bytes:
    data = getattr(exc, "data", None)
    if isinstance(data, str) and data.startswith("0x"):
        return bytes.fromhex(data[2:])
    if isinstance(data, bytes):
        return data
    text = str(exc)
    marker = text.find("0x")
    if marker != -1:
        hexpart = text[marker + 2:].split()[0].strip("',)")
        try:
            return bytes.fromhex(hexpart)
        except ValueError:
            pass
    return text.encode()


@pytest.fixture(scope="module")
def fork():
    rpc = _require_env()
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    log_path = Path(tempfile.mkdtemp(prefix="vs-anvil-")) / "anvil.log"
    log_file = log_path.open("w")
    proc = subprocess.Popen(
        [_anvil(), "--fork-url", rpc, "--port", str(port), "--gas-limit", "100000000", "--silent"],
        stdout=log_file, stderr=subprocess.STDOUT,
    )
    try:
        _wait_rpc(url)
        w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 180}))
        yield {"w3": w3, "url": url, "log": log_path}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()


def _configure(fork) -> dict:
    from ipor_fusion.config.roles import Roles
    from ipor_fusion.core.access import AccessManager
    from ipor_fusion.core.context import Web3Context
    from ipor_fusion.core.fusion_factory import FusionFactory
    from ipor_fusion.core.plasma_vault import PlasmaVault
    from ipor_fusion.types import ChainId

    from deploy.encoders.feeds import build_get_asset_price, build_middleware_set_asset_prices_sources
    from deploy.encoders.substrates import encode_substrates
    from deploy.encoders.verification_swapper import (
        ENTER_SELECTOR,
        FOREIGN_ENTER_SELECTORS,
        MAINNET_EXECUTOR,
        MAINNET_FUSE,
        MAINNET_MARKET_ID,
        MAINNET_SLIPPAGE_REVERSE_WAD,
    )

    w3 = fork["w3"]
    snapshot = json.loads((ROOT / "contexts/ipor-abi/mainnet-ethereum-fusion.json").read_text())["addresses"]
    context = json.loads((ROOT / "contexts/mainnet-ethereum-fusion.json").read_text())
    fuse = Web3.to_checksum_address(snapshot["SwapFuseUniversalTokenSwapperWithVerificationV2"])
    assert fuse == MAINNET_FUSE, "ipor-abi snapshot no longer points at the fuse this encoder was pinned to"
    weth = Web3.to_checksum_address(context["tokens"]["WETH"])
    wsteth = Web3.to_checksum_address(context["tokens"]["WSTETH"])
    factory_addr = Web3.to_checksum_address(snapshot["IporFusionFactoryProxy"])
    balance_v2 = Web3.to_checksum_address(snapshot["BalanceFuseUniversalTokenSwapperV2"])
    balance_erc20 = Web3.to_checksum_address(snapshot["BalanceFuseErc20"])
    shared_oracle = Web3.to_checksum_address(snapshot["PriceOracleMiddlewareUsdWithRolesProxy"])
    from deploy.encoders.feeds import build_middleware_set_asset_prices_sources

    code = bytes(w3.eth.get_code(fuse))
    assert b"\x63" + ENTER_SELECTOR in code, "live bytecode lost PUSH4 0x44ce06fa"
    for name, foreign in FOREIGN_ENTER_SELECTORS.items():
        assert b"\x63" + foreign not in code, f"live bytecode gained the {name} enter selector"
    assert _call(w3, fuse, "MARKET_ID()", output=["uint256"]) == MAINNET_MARKET_ID
    assert _call(w3, fuse, "SLIPPAGE_REVERSE()", output=["uint256"]) == MAINNET_SLIPPAGE_REVERSE_WAD
    executor = Web3.to_checksum_address(_call(w3, fuse, "EXECUTOR()", output=["address"]))
    assert executor == MAINNET_EXECUTOR
    print(f"[rehearsal] fuse {fuse} market {MAINNET_MARKET_ID} executor {executor} "
          f"cap {MAINNET_SLIPPAGE_REVERSE_WAD} code {len(code)} bytes")

    pool = Web3.to_checksum_address(_call(
        w3, UNI_V3_FACTORY, "getPool(address,address,uint24)", [weth, wsteth, POOL_FEE], ["address"],
    ))
    assert pool == WETH_WSTETH_POOL, f"fee-{POOL_FEE} pool moved: {pool}"
    router_code = bytes(w3.eth.get_code(SWAP_ROUTER_02))
    assert b"\x63" + sel(EXACT_INPUT_SINGLE) in router_code

    chain_id = ChainId(w3.eth.chain_id)
    ctx = Web3Context(w3, chain_id, private_key=ANVIL_KEY)
    signer = Web3.to_checksum_address(ANVIL_ADDRESS)
    factory = FusionFactory(factory_addr)
    receipt = factory.clone(
        asset_name="Verification Swapper Rehearsal",
        asset_symbol="vsWETH",
        underlying_token=weth,
        redemption_delay_seconds=1,
        owner=signer,
        dao_fee_package_index=0,
    ).send(ctx)
    instance = factory.decode_clone_receipt(receipt)
    vault_addr = Web3.to_checksum_address(instance.plasma_vault)
    print(f"[rehearsal] cloned vault {vault_addr} tx {receipt['transactionHash'].hex()} "
          f"gas {receipt['gasUsed']}")

    access = AccessManager(instance.access_manager)
    vault = PlasmaVault(vault_addr)
    for role in (Roles.ATOMIST_ROLE,):
        access.grant_role(role, signer, 0).send(ctx)
    for role in (
        Roles.FUSE_MANAGER_ROLE,
        Roles.ALPHA_ROLE,
        Roles.WHITELIST_ROLE,
        Roles.PRICE_ORACLE_MIDDLEWARE_MANAGER_ROLE,
    ):
        access.grant_role(role, signer, 0).send(ctx)

    price_manager = Web3.to_checksum_address(instance.price_manager)
    if not _prices(w3, price_manager, [weth, wsteth]):
        sources = [
            Web3.to_checksum_address(_call(w3, shared_oracle, "getSourceOfAssetPrice(address)", [asset], ["address"]))
            for asset in (weth, wsteth)
        ]
        if any(int(s, 16) == 0 for s in sources):
            pytest.fail(f"vault oracle cannot price WETH/wstETH and the shared middleware has no custom source {sources}")
        ctx.send(price_manager, build_middleware_set_asset_prices_sources([weth, wsteth], sources))
        if not _prices(w3, price_manager, [weth, wsteth]):
            pytest.fail("vault oracle still cannot price WETH/wstETH after copying shared sources")
    weth_px, weth_dec = _price(w3, price_manager, weth)
    wst_px, wst_dec = _price(w3, price_manager, wsteth)
    print(f"[rehearsal] oracle WETH {weth_px / 10**weth_dec:.4f} USD  wstETH {wst_px / 10**wst_dec:.4f} USD")

    deposit_role = access.get_target_function_role(vault_addr, sel("deposit(uint256,address)")).call(ctx)
    public = 2**64 - 1
    if int(deposit_role) not in (public, int(Roles.WHITELIST_ROLE)):
        vault.convert_to_public_vault().send(ctx)
    cap = vault.get_total_supply_cap().call(ctx)
    if int(cap) < DEPOSIT * 100:
        vault.set_total_supply_cap(10**30).send(ctx)

    vault.add_fuses([fuse]).send(ctx)
    vault.add_balance_fuse(MAINNET_MARKET_ID, balance_v2).send(ctx)
    vault.add_balance_fuse(7, balance_erc20).send(ctx)
    vault.update_dependency_balance_graphs([MAINNET_MARKET_ID], [[7]]).send(ctx)

    helper_runtime = _compile_helper()
    helper = Web3.to_checksum_address("0xF14E000000000000000000000000000000000001")
    w3.provider.make_request("anvil_setCode", [helper, "0x" + helper_runtime])
    haircut_sig = "haircut(address,address,address,uint24,uint256)"
    substrates = encode_substrates("universal_selector_substrate", [
        {"kind": "token", "address": weth},
        {"kind": "token", "address": wsteth},
        {"kind": "target", "target": weth, "selector": "0x" + sel(APPROVE).hex()},
        {"kind": "target", "target": SWAP_ROUTER_02, "selector": "0x" + sel(EXACT_INPUT_SINGLE).hex()},
        {"kind": "target", "target": helper, "selector": "0x" + sel(haircut_sig).hex()},
    ])
    vault.grant_market_substrates(MAINNET_MARKET_ID, substrates).send(ctx)
    granted = {bytes(w) for w in vault.get_market_substrates(MAINNET_MARKET_ID).call(ctx)}
    assert set(substrates) <= granted
    on_vault = {Web3.to_checksum_address(a) for a in vault.get_fuses().call(ctx)}
    assert fuse in on_vault
    print(f"[rehearsal] granted {len(substrates)} market-{MAINNET_MARKET_ID} selector substrates; fuse on vault")

    _wrap_weth(w3, signer, DEPOSIT)
    ctx.send(weth, sel(APPROVE) + encode(["address", "uint256"], [vault_addr, DEPOSIT]))
    vault.deposit(DEPOSIT, signer).send(ctx)
    assert _balance(w3, weth, vault_addr) == DEPOSIT
    print(f"[rehearsal] deposited {DEPOSIT} WETH")

    return {
        "w3": w3, "ctx": ctx, "vault": vault, "vault_addr": vault_addr, "signer": signer,
        "fuse": fuse, "weth": weth, "wsteth": wsteth, "executor": executor, "helper": helper,
        "haircut_sig": haircut_sig, "weth_px": weth_px, "weth_dec": weth_dec,
        "wst_px": wst_px, "wst_dec": wst_dec,
    }


def _prices(w3, oracle: str, assets: list[str]) -> bool:
    for asset in assets:
        try:
            _price(w3, oracle, asset)
        except Exception:
            return False
    return True


def _price(w3, oracle: str, asset: str) -> tuple[int, int]:
    from deploy.encoders.feeds import build_get_asset_price
    raw = w3.eth.call({"to": oracle, "data": build_get_asset_price(asset)})
    price, decimals = decode(["uint256", "uint256"], bytes(raw))
    return int(price), int(decimals)


def _balance(w3, token: str, who: str) -> int:
    return int(_call(w3, token, "balanceOf(address)", [who], ["uint256"]))


def _wrap_weth(w3, signer: str, amount: int) -> None:
    from eth_account import Account
    tx = {
        "from": signer,
        "to": Web3.to_checksum_address("0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"),
        "data": sel("deposit()"),
        "value": amount,
        "nonce": w3.eth.get_transaction_count(signer),
        "chainId": w3.eth.chain_id,
        "gas": 100_000,
        "maxFeePerGas": w3.eth.gas_price * 2 + 1,
        "maxPriorityFeePerGas": 1_000_000_000,
    }
    signed = Account.from_key(ANVIL_KEY).sign_transaction(tx)
    receipt = w3.eth.wait_for_transaction_receipt(w3.eth.send_raw_transaction(signed.raw_transaction))
    assert receipt.status == 1


def _route(env, amount: int, recipient: str) -> tuple[list[str], list[bytes]]:
    approve = sel(APPROVE) + encode(["address", "uint256"], [SWAP_ROUTER_02, amount])
    swap = sel(EXACT_INPUT_SINGLE) + encode(
        ["(address,address,uint24,address,uint256,uint256,uint160)"],
        [(env["weth"], env["wsteth"], POOL_FEE, recipient, amount, 0, 0)],
    )
    return [env["weth"], SWAP_ROUTER_02], [approve, swap]


def _execute_call(env, action) -> None:
    from ipor_fusion.core.fuse_action import FuseAction
    payload = FuseAction.encode_execute_payload([action], "execute((address,bytes)[])")
    env["w3"].eth.call({"from": env["signer"], "to": env["vault_addr"], "data": payload})


def test_mainnet_fork_rehearsal(fork):
    from ipor_fusion.core.fuse_action import FuseAction

    from deploy.encoders.verification_swapper import (
        ENTER_SELECTOR,
        UniversalTokenSwapperWithVerificationFuse,
        encode_enter,
    )

    env = _configure(fork)
    swapper = UniversalTokenSwapperWithVerificationFuse(env["fuse"])
    targets, call_datas = _route(env, SWAP_AMOUNT, env["executor"])
    action = swapper.enter(
        token_in=env["weth"], token_out=env["wsteth"], amount_in=SWAP_AMOUNT,
        targets=targets, call_datas=call_datas,
    )
    assert action.data[:4] == ENTER_SELECTOR == bytes.fromhex("44ce06fa")

    weth_before = _balance(env["w3"], env["weth"], env["vault_addr"])
    wst_before = _balance(env["w3"], env["wsteth"], env["vault_addr"])
    receipt = env["vault"].execute([action]).send(env["ctx"])
    assert receipt.status == 1
    weth_spent = weth_before - _balance(env["w3"], env["weth"], env["vault_addr"])
    wst_got = _balance(env["w3"], env["wsteth"], env["vault_addr"]) - wst_before
    assert weth_spent == SWAP_AMOUNT
    assert wst_got > 0
    usd_in = weth_spent * env["weth_px"]
    usd_out = wst_got * env["wst_px"]
    ratio = usd_out / usd_in
    print(f"[rehearsal] swap tx {receipt['transactionHash'].hex()} gas {receipt['gasUsed']} "
          f"spent {weth_spent} WETH got {wst_got} wstETH usd_out/in {ratio:.6f}")
    assert ratio >= 0.98, "production route breached the fuse cap; the success path is not a fair swap"
    assert ratio < 1.02, "pool and oracle diverged by more than 2%; the cap regression would not be meaningful"

    # 90% of a fair swap is under the immutable 2% cap. Same substrates, same pool.
    haircut_amount = SWAP_AMOUNT
    approve_helper = sel(APPROVE) + encode(["address", "uint256"], [env["helper"], haircut_amount])
    haircut = sel(env["haircut_sig"]) + encode(
        ["address", "address", "address", "uint24", "uint256"],
        [SWAP_ROUTER_02, env["weth"], env["wsteth"], POOL_FEE, haircut_amount],
    )
    short = swapper.enter(
        token_in=env["weth"], token_out=env["wsteth"], amount_in=haircut_amount,
        targets=[env["weth"], env["helper"]], call_datas=[approve_helper, haircut],
    )
    with pytest.raises(Exception) as cap_err:
        _execute_call(env, short)
    cap_data = _revert_bytes(cap_err.value)
    print(f"[rehearsal] 90% output reverted: {cap_err.value}")
    assert SLIPPAGE_FAIL in cap_data, f"cap breach did not revert SlippageFail, got {cap_data.hex()}"
    assert 0.90 * ratio < 0.98

    # The ABI ipor-fusion 4.4.0 would emit for the plain fuse. This bytecode does not dispatch it.
    legacy = sel(LEGACY_ENTER) + encode(
        ["(address,address,uint256,(address[],bytes[]))"],
        [(env["weth"], env["wsteth"], SWAP_AMOUNT, (targets, call_datas))],
    )
    assert legacy[:4] == bytes.fromhex("950ca9fa")
    assert legacy[:4] != encode_enter(
        token_in=env["weth"], token_out=env["wsteth"], amount_in=SWAP_AMOUNT,
        targets=targets, call_datas=call_datas,
    )[:4]
    wrong = FuseAction(fuse=env["fuse"], data=legacy)
    with pytest.raises(Exception) as abi_err:
        _execute_call(env, wrong)
    print(f"[rehearsal] LEGACY selector 0x950ca9fa reverted: {abi_err.value}")
    assert SLIPPAGE_FAIL not in _revert_bytes(abi_err.value)
