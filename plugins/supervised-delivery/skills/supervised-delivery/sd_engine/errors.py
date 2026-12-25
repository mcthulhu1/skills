"""Exception hierarchy for supervised delivery errors."""



class DeliveryError(Exception):
    exit_code = 3


class ContractError(DeliveryError):
    exit_code = 2


class BudgetExhausted(DeliveryError):
    exit_code = 5

    def __init__(self, message, budget_key=None, used=None, required=None):
        super().__init__(message)
        self.budget_key = budget_key
        self.used = used
        self.required = required


class ScopeOwnerStop(DeliveryError):
    exit_code = 5


class ControllerDecisionError(DeliveryError):
    exit_code = 5

    def __init__(self, message, intent_id, reason):
        super().__init__(message)
        self.intent_id = intent_id
        self.reason = reason


class LockBusy(DeliveryError):
    exit_code = 4


class Interrupted(DeliveryError):
    exit_code = 130


class ProfileError(ValueError):
    pass
