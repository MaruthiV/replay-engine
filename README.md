# Nasdaq market data replay and recovery

A missing update can leave a backtest using a quote that has already disappeared from Nasdaq’s book. This C++20 engine replays historical ITCH messages to measure how long that error lasts.

## One missing AAPL execution

On December 30, 2019, an 18-share execution moved AAPL’s best ask from **$289.47 to $289.50**. The bid held at $289.42. I dropped the packet carrying that execution and the consumer still saw a **5¢ spread**. The clean feed showed **8¢**.

![AAPL spread over simulated time. The clean feed widens to 8 cents while skip stays at 5. The shaded band marks recovery, which finishes at 26.27 milliseconds.](results/episode.png)

The next packet exposed the gap **21.27 ms** later. Recovery took another **5 ms**. By then, both paths showed a 7¢ spread. Skip still showed **39 shares** at the best ask. The clean and recovered books held **21**. [Episode data](results/episode.json)

## Skip, stop, or recover?

On the held-out session, October 30, I replayed AAPL and MSFT under 120 simulated losses of 1, 2, or 4 packets. Both percentages use every 10 ms sample where the clean feed had a two-sided quote during continuous trading.

| Gap policy | Usable quote | Wrong quote marked valid |
| --- | ---: | ---: |
| Skip the gap | 100% | 35.11% |
| Stop publishing at detection | 38.42% | 0.00116% |
| Recover and resume | 99.9991% | 0.00195% |

A wrong price **or size** counts as a wrong quote. Delivery times are simulated. [Results for both sessions](results/study.json)

## How recovery works

```mermaid
flowchart LR
    V([Valid]) -->|Sequence gap| S([Stale])
    S -->|Caught up in order| V
    S -->|Resend fails or limit reached| U([Unavailable])
```

The receiver buffers later messages until the missing range arrives. At recovery, it checks every order and price level against the clean book at the same sequence. An independent Python implementation verifies the C++ book at selected checkpoints. [Receiver](src/receiver.cpp) · [Reference checks](results/verification.json)

## Run it

```sh
python3 experiments/demo.py
```

The offline demo builds the engine, replays a missing order deletion, and prints the recorded AAPL timeline. Requires Python 3.10+, CMake 3.20+, a C++20 compiler, and zlib headers.

[Replay the AAPL execution from Nasdaq data](examples/commands.txt) · [CPU benchmarks](results/benchmarks.json)
