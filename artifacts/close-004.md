# Daily settlement — close 4

- Published: 2026-12-11T18:07:17Z
- Close digest: `fe9b97c171125406db61dbe78426ca5036e6bafaa2686fe334cb4bcc92680cb5`
- Overall total: **0**
- Region totals: `north`=0, `south`=0

## Balances

| Region | Account | Quantity | Source region | Position | Revision | Business day | Withdrawal position | Withdrawal revision |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| south | B | 0 | south | 2 | 10 | 9 | 5 | 12 |

## Resumable source positions

| Region | Position | Revision |
| --- | ---: | ---: |
| north | 3 | 3 |
| south | 5 | 12 |

## Coverage proofs

- `north` position 2 revision 2: covered []; observed ['A']; proved absent ['A']; proof `b1655931926970832f513e0689b21bf286dd37517dd33711ecb1f6fde9571a77`
- `south` position 3 revision 11: covered ['B']; observed ['B']; proved absent []; proof `d803b8998a220ec56b15a3ad9bdb5a2c3bc103ee94cfdcd2f606787033a98c6b`

## Withdrawal decisions

- `N-WD-001` (`north` position 3) for B x8: eligible=false, applied=false — issuer is not the owning region
- `S-WD-001` (`south` position 5) for B x8: eligible=true, applied=true — authorized withdrawal applied

## Adopted-revision decisions

- `north` position 1 revision 1 (`balance`): accepted — initial balance adopted
- `south` position 1 revision 9 (`balance`): accepted — initial balance adopted
- `north` position 2 revision 2 (`manifest`): accepted — complete manifest recorded; retracted A
- `south` position 2 revision 10 (`balance`): accepted — newer source revision adopted
- `south` position 3 revision 11 (`manifest`): accepted — complete manifest recorded
- `north` position 3 revision 3 (`withdrawal`): rejected — issuer is not the owning region
- `south` position 4 revision 9 (`balance`): ignored — older source revision cannot resurrect a balance
- `south` position 5 revision 12 (`withdrawal`): accepted — authorized withdrawal applied

## Supersession

- This close supersedes: 3
