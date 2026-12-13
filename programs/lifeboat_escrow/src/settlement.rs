//! Escrow split. Mirrors `packages/schema/rust/src/settlement.rs` and
//! `docs/settlement-terms.md`; checked against `settlement_v1.json` in tests.

pub const MAX_AMOUNT: u64 = 1_000_000_000_000_000;
pub const MAX_UNITS_OR_RATE: u64 = 1_000_000_000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Economics {
    pub escrow: u64,
    pub rate: u64,
    pub max_units: u64,
    pub seller_comp: u64,
    pub fee_rate: u64,
    pub fee_cap: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Split {
    pub provider: u64,
    pub seller: u64,
    pub fee: u64,
    pub refund: u64,
}

impl Economics {
    /// Opening invariant: the escrow covers every obligation the terms can create.
    pub fn validate(&self) -> Option<()> {
        let amounts = [self.escrow, self.seller_comp, self.fee_cap];
        let small = [self.rate, self.max_units, self.fee_rate];
        if amounts.iter().any(|v| *v > MAX_AMOUNT) || small.iter().any(|v| *v > MAX_UNITS_OR_RATE) {
            return None;
        }
        if self.escrow == 0 {
            return None;
        }
        let worst = self
            .max_units
            .checked_mul(self.rate)?
            .checked_add(self.seller_comp)?
            .checked_add(self.fee_cap)?;
        (worst <= self.escrow).then_some(())
    }
}

pub fn split(e: &Economics, accepted: u64, interrupted: bool, resumed: bool) -> Option<Split> {
    e.validate()?;
    if accepted > e.max_units {
        return None;
    }
    if !interrupted {
        if accepted != 0 || resumed {
            return None;
        }
        return Some(Split {
            provider: 0,
            seller: 0,
            fee: 0,
            refund: e.escrow,
        });
    }
    let provider = accepted.checked_mul(e.rate)?;
    let fee = if resumed {
        accepted.checked_mul(e.fee_rate)?.min(e.fee_cap)
    } else {
        0
    };
    let refund = e
        .escrow
        .checked_sub(provider)?
        .checked_sub(e.seller_comp)?
        .checked_sub(fee)?;
    Some(Split {
        provider,
        seller: e.seller_comp,
        fee,
        refund,
    })
}
