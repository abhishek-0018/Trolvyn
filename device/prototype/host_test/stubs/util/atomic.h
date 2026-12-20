#pragma once
// Single-threaded simulation: the block simply runs once.
#define ATOMIC_RESTORESTATE 0
#define ATOMIC_BLOCK(type) for (int atomic_once_ = 1; atomic_once_; atomic_once_ = 0)
