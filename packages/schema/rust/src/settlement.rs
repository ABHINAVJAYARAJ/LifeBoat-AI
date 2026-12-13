//! Settlement arithmetic in integer base units with checked math.
//! See docs/settlement-terms.md.

pub const MAX_BASE_UNITS: u64 = 1_000_000_000_000_000;
pub const MAX_UNITS: u64 = 1_000_000_000;
pub const MAX_RATE: u64 = 1_000_000_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Terms {
    pub escrow: u64,
    pub rate: u64,
    pub max_units: u64,
    pub seller_comp: u64,
    pub fee_rate: u64,
    pub fee_cap: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Settlement {
    pub provider: u64,
    pub seller: u64,
    pub fee: u64,
    pub refund: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    AmountOutOfBounds,
    EscrowBelowObligations,
    AcceptedOutOfRange,
    NotInterrupted,
}

impl Terms {
    pub fn validate(&self) -> Result<(), Error> {
        if self.escrow > MAX_BASE_UNITS
            || self.seller_comp > MAX_BASE_UNITS
            || self.fee_cap > MAX_BASE_UNITS
            || self.max_units > MAX_UNITS
            || self.rate > MAX_RATE
            || self.fee_rate > MAX_RATE
        {
            return Err(Error::AmountOutOfBounds);
        }
        let obligations = self
            .max_units
            .checked_mul(self.rate)
            .and_then(|v| v.checked_add(self.seller_comp))
            .and_then(|v| v.checked_add(self.fee_cap))
            .ok_or(Error::AmountOutOfBounds)?;
        if obligations > self.escrow {
            return Err(Error::EscrowBelowObligations);
        }
        Ok(())
    }
}

pub fn settle(
    terms: &Terms,
    accepted: u64,
    interrupted: bool,
    resumed: bool,
) -> Result<Settlement, Error> {
    terms.validate()?;
    if accepted > terms.max_units {
        return Err(Error::AcceptedOutOfRange);
    }
    if !interrupted {
        if accepted != 0 || resumed {
            return Err(Error::NotInterrupted);
        }
        return Ok(Settlement {
            provider: 0,
            seller: 0,
            fee: 0,
            refund: terms.escrow,
        });
    }
    let provider = accepted
        .checked_mul(terms.rate)
        .ok_or(Error::AmountOutOfBounds)?;
    let fee = if resumed {
        accepted
            .checked_mul(terms.fee_rate)
            .ok_or(Error::AmountOutOfBounds)?
            .min(terms.fee_cap)
    } else {
        0
    };
    let refund = terms
        .escrow
        .checked_sub(provider)
        .and_then(|v| v.checked_sub(terms.seller_comp))
        .and_then(|v| v.checked_sub(fee))
        .ok_or(Error::EscrowBelowObligations)?;
    Ok(Settlement {
        provider,
        seller: terms.seller_comp,
        fee,
        refund,
    })
}
