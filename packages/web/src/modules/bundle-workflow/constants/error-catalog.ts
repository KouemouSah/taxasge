/**
 * Bundle workflow — error catalog.
 *
 * Maps backend metier codes (bundle_workflow_routes.py _error_messages)
 * to a user-facing title + hint + CTA (retry / back / support / inline).
 *
 * Any code not in this catalog falls through to the generic fallback.
 * The title and hint are localized es/fr/en; the actionable `message`
 * comes from the backend StructuredApiError (already localized).
 *
 * Plan: .claude/plans/BUNDLE_DEBUG_PHASE3_PLAN.md §2.5
 */

export type BundleErrorCtaType = 'retry' | 'back' | 'support' | 'inline' | 'none' | 'view_request'

export interface BundleErrorCatalogEntry {
  /** Short title shown above the message */
  title: { es: string; fr: string; en: string }
  /** Optional hint explaining the recovery path */
  hint: { es: string; fr: string; en: string } | null
  /** Recommended user action */
  cta: BundleErrorCtaType
  /** Cooldown in ms before retry is allowed (only applies to cta=retry) */
  retryCooldownMs?: number
}

export const BUNDLE_ERROR_CATALOG: Record<string, BundleErrorCatalogEntry> = {
  // ── 409 — race conditions ─────────────────────────────────────
  PAYMENT_ALREADY_IN_PROGRESS: {
    title: {
      es: 'Pago ya registrado',
      fr: 'Paiement déjà enregistré',
      en: 'Payment already registered',
    },
    hint: {
      es: 'Su pago ya fue registrado exitosamente. Puede consultar el estado de su solicitud.',
      fr: 'Votre paiement a déjà été enregistré avec succès. Vous pouvez consulter l\'état de votre demande.',
      en: 'Your payment has already been registered successfully. You can check the status of your request.',
    },
    cta: 'view_request',
    retryCooldownMs: 0,
  },
  OBLIGATION_RACE_CONDITION: {
    title: {
      es: 'Obligaciones bloqueadas',
      fr: 'Obligations verrouillées',
      en: 'Obligations locked',
    },
    hint: {
      es: 'Otro usuario está pagando estas obligaciones. Reintente en unos segundos.',
      fr: 'Un autre utilisateur paie ces obligations. Réessayez dans quelques secondes.',
      en: 'Another user is paying these obligations. Retry in a few seconds.',
    },
    cta: 'retry',
    retryCooldownMs: 3000,
  },
  LICENSE_ALREADY_COMPLETE: {
    title: {
      es: 'Ya pagado',
      fr: 'Déjà réglé',
      en: 'Already paid',
    },
    hint: {
      es: 'Todas las obligaciones de este año fiscal ya están pagadas.',
      fr: 'Toutes les obligations de cet exercice sont déjà payées.',
      en: 'All obligations for this fiscal year are already paid.',
    },
    cta: 'back',
  },

  PROCESSING_MODE_LOCKED: {
    title: {
      es: 'Modo de pago bloqueado',
      fr: 'Mode de paiement verrouillé',
      en: 'Payment mode locked',
    },
    hint: {
      es: 'El modo elegido en el primer pago del año se mantiene. Vuelva atrás y continúe con ese modo.',
      fr: 'Le mode choisi au premier paiement de l\'année est conservé. Revenez en arrière et poursuivez avec ce mode.',
      en: 'The mode chosen at the first payment of the year is kept. Go back and continue with that mode.',
    },
    cta: 'back',
  },
  CONSOLIDATED_REQUIRES_ALL: {
    title: {
      es: 'Modo B: todo a la vez',
      fr: 'Mode B : tout en une fois',
      en: 'Mode B: everything at once',
    },
    hint: {
      es: 'El Modo B exige pagar todas las obligaciones pendientes. Seleccione todas o elija el Modo A.',
      fr: 'Le Mode B exige de payer toutes les obligations en attente. Sélectionnez-les toutes ou choisissez le Mode A.',
      en: 'Mode B requires paying every pending obligation. Select them all or choose Mode A.',
    },
    cta: 'inline',
  },

  // ── 404 — not found ───────────────────────────────────────────
  LICENSE_NOT_FOUND: {
    title: {
      es: 'Licencia no encontrada',
      fr: 'Licence introuvable',
      en: 'License not found',
    },
    hint: null,
    cta: 'back',
  },
  COMPANY_NOT_FOUND: {
    title: {
      es: 'Empresa no encontrada',
      fr: 'Entreprise introuvable',
      en: 'Company not found',
    },
    hint: null,
    cta: 'back',
  },

  // ── 403 — forbidden ───────────────────────────────────────────
  LICENSE_SUSPENDED: {
    title: {
      es: 'Licencia suspendida',
      fr: 'Licence suspendue',
      en: 'License suspended',
    },
    hint: {
      es: 'Su licencia está suspendida. Contacte la administración para más información.',
      fr: 'Votre licence est suspendue. Contactez l\'administration pour plus d\'informations.',
      en: 'Your license is suspended. Contact the administration for more information.',
    },
    cta: 'support',
  },

  // ── 422 — business validation ─────────────────────────────────
  LICENSE_NOT_PAYABLE: {
    title: {
      es: 'Licencia no pagable',
      fr: 'Licence non payable',
      en: 'License not payable',
    },
    hint: {
      es: 'El estado actual de la licencia no permite el pago.',
      fr: 'Le statut actuel de la licence ne permet pas le paiement.',
      en: 'The current license status does not allow payment.',
    },
    cta: 'back',
  },
  NO_PAYABLE_OBLIGATIONS: {
    title: {
      es: 'Sin obligaciones pendientes',
      fr: 'Aucune obligation en attente',
      en: 'No pending obligations',
    },
    hint: null,
    cta: 'back',
  },
  NO_OBLIGATIONS_SELECTED: {
    title: {
      es: 'Selección vacía',
      fr: 'Sélection vide',
      en: 'Empty selection',
    },
    hint: {
      es: 'En Modo A, debe seleccionar al menos una obligación.',
      fr: 'En Mode A, vous devez sélectionner au moins une obligation.',
      en: 'In Mode A, you must select at least one obligation.',
    },
    cta: 'inline',
  },
  INVALID_PROCESSING_MODE: {
    title: {
      es: 'Modo inválido',
      fr: 'Mode invalide',
      en: 'Invalid mode',
    },
    hint: null,
    cta: 'back',
  },
  INVALID_PAYMENT_METHOD: {
    title: {
      es: 'Método de pago no soportado',
      fr: 'Méthode de paiement non supportée',
      en: 'Payment method not supported',
    },
    hint: null,
    cta: 'inline',
  },
  PHONE_REQUIRED: {
    title: {
      es: 'Teléfono requerido',
      fr: 'Téléphone requis',
      en: 'Phone number required',
    },
    hint: {
      es: 'Formato: +240 XXX XXX XXX',
      fr: 'Format : +240 XXX XXX XXX',
      en: 'Format: +240 XXX XXX XXX',
    },
    cta: 'inline',
  },

  // ── Payment routing refusals (phase F6b) — the backend message is
  //    already localized; the payer fixes the method / phone inline ──
  PHONE_INVALID: {
    title: {
      es: 'Teléfono no válido',
      fr: 'Téléphone invalide',
      en: 'Invalid phone number',
    },
    hint: {
      es: '9 cifras que empiecen por 222, 333, 551 o 555 (con o sin +240).',
      fr: '9 chiffres commençant par 222, 333, 551 ou 555 (avec ou sans +240).',
      en: '9 digits starting with 222, 333, 551 or 555 (with or without +240).',
    },
    cta: 'inline',
  },
  METHOD_NOT_AVAILABLE: {
    title: {
      es: 'Método no disponible',
      fr: 'Mode indisponible',
      en: 'Method unavailable',
    },
    hint: {
      es: 'Elija otro método de pago, por ejemplo en ventanilla.',
      fr: 'Choisissez un autre mode de paiement, par exemple au guichet.',
      en: 'Choose another payment method, for example at the counter.',
    },
    cta: 'inline',
  },
  PROVIDER_REQUIRED: {
    title: {
      es: 'Elija un monedero',
      fr: 'Choisissez un portefeuille',
      en: 'Choose a wallet',
    },
    hint: {
      es: 'Varios monederos móviles están disponibles: elija otro método o contacte con soporte.',
      fr: 'Plusieurs portefeuilles mobiles sont disponibles : choisissez un autre mode ou contactez le support.',
      en: 'Several mobile wallets are available: choose another method or contact support.',
    },
    cta: 'support',
  },
  PROVIDER_NOT_AVAILABLE: {
    title: {
      es: 'Monedero no disponible',
      fr: 'Portefeuille indisponible',
      en: 'Wallet unavailable',
    },
    hint: {
      es: 'Elija otro método de pago o inténtelo más tarde.',
      fr: 'Choisissez un autre mode de paiement ou réessayez plus tard.',
      en: 'Choose another payment method or try again later.',
    },
    cta: 'inline',
  },

  // ── 503 — external gateway ────────────────────────────────────
  PAYMENT_INITIATION_FAILED: {
    title: {
      es: 'Pasarela de pago no disponible',
      fr: 'Passerelle de paiement indisponible',
      en: 'Payment gateway unavailable',
    },
    hint: {
      es: 'No pudimos conectar con BANGE. Reintente en unos minutos.',
      fr: 'Impossible de se connecter à BANGE. Réessayez dans quelques minutes.',
      en: 'Could not connect to BANGE. Retry in a few minutes.',
    },
    cta: 'retry',
    retryCooldownMs: 10000,
  },

  // ── 500 — server / integrity (should contact support) ────────
  BUNDLE_SR_MISSING_LICENSE_ID: {
    title: {
      es: 'Error interno',
      fr: 'Erreur interne',
      en: 'Internal error',
    },
    hint: {
      es: 'La solicitud no está vinculada a una licencia. Contacte el soporte.',
      fr: 'La demande n\'est pas liée à une licence. Contactez le support.',
      en: 'The request is not linked to a license. Contact support.',
    },
    cta: 'support',
  },
  BUNDLE_SR_MISSING_FISCAL_YEAR: {
    title: {
      es: 'Error interno',
      fr: 'Erreur interne',
      en: 'Internal error',
    },
    hint: {
      es: 'Falta el año fiscal. Contacte el soporte.',
      fr: 'Année fiscale manquante. Contactez le support.',
      en: 'Missing fiscal year. Contact support.',
    },
    cta: 'support',
  },
  BUNDLE_INTEGRITY_ERROR: {
    title: {
      es: 'Error de integridad',
      fr: 'Erreur d\'intégrité',
      en: 'Integrity error',
    },
    hint: {
      es: 'La solicitud no cumple con las reglas del paquete. Contacte el soporte.',
      fr: 'La demande ne respecte pas les règles du forfait. Contactez le support.',
      en: 'The request does not meet bundle rules. Contact support.',
    },
    cta: 'support',
  },
  DATABASE_CONSTRAINT_VIOLATION: {
    title: {
      es: 'Conflicto de datos',
      fr: 'Conflit de données',
      en: 'Data conflict',
    },
    hint: {
      es: 'La operación viola una regla de la base de datos. Contacte el soporte.',
      fr: 'L\'opération viole une règle de la base de données. Contactez le support.',
      en: 'The operation violates a database rule. Contact support.',
    },
    cta: 'support',
  },

  // ── Client-side synthetic codes ───────────────────────────────
  NETWORK_ERROR: {
    title: {
      es: 'Sin conexión',
      fr: 'Pas de connexion',
      en: 'No connection',
    },
    hint: {
      es: 'Verifique su red y reintente.',
      fr: 'Vérifiez votre réseau et réessayez.',
      en: 'Check your network and retry.',
    },
    cta: 'retry',
    retryCooldownMs: 2000,
  },
  // ── Instalment plans (phase L3) ───────────────────────────────
  PLAN_ALREADY_ACTIVE: {
    title: { es: 'Plan ya en curso', fr: 'Plan déjà en cours', en: 'Plan already active' },
    hint: {
      es: 'Esta licencia ya tiene un plan a plazos: pague su próxima cuota desde la ficha de la empresa.',
      fr: 'Cette licence a déjà un plan échelonné : payez sa prochaine échéance depuis la fiche entreprise.',
      en: 'This licence already has an instalment plan: pay its next tranche from the company page.',
    },
    cta: 'back',
  },
  PLAN_NOT_FOUND: {
    title: { es: 'Plan no encontrado', fr: 'Plan introuvable', en: 'Plan not found' },
    hint: {
      es: 'Recargue la página para ver el estado actual de la licencia.',
      fr: 'Rechargez la page pour voir l\'état actuel de la licence.',
      en: 'Reload the page to see the licence\'s current state.',
    },
    cta: 'back',
  },
  PLAN_NOT_ACTIVE: {
    title: { es: 'Plan cerrado', fr: 'Plan clôturé', en: 'Plan closed' },
    hint: {
      es: 'El plan fue completado, anulado o incumplido. El saldo restante se paga en una sola vez.',
      fr: 'Le plan est soldé, annulé ou défaillant. Le reste dû se paie en une fois.',
      en: 'The plan was completed, cancelled or defaulted. The remaining balance is paid at once.',
    },
    cta: 'back',
  },
  PLAN_ALREADY_STARTED: {
    title: { es: 'Anulación imposible', fr: 'Annulation impossible', en: 'Cannot cancel' },
    hint: {
      es: 'Ya hay cuotas pagadas: solo un supervisor puede anular el plan. Contacte el soporte.',
      fr: 'Des échéances sont déjà payées : seul un superviseur peut annuler le plan. Contactez le support.',
      en: 'Tranches are already paid: only a supervisor can cancel the plan. Contact support.',
    },
    cta: 'support',
  },
  PLAN_PAYMENT_IN_PROGRESS: {
    title: { es: 'Pago en curso', fr: 'Paiement en cours', en: 'Payment in progress' },
    hint: {
      es: 'Una cuota se está pagando. Espere su resultado antes de reintentar.',
      fr: 'Une échéance est en cours de paiement. Attendez son résultat avant de réessayer.',
      en: 'A tranche is being paid. Wait for its result before retrying.',
    },
    cta: 'retry',
    retryCooldownMs: 10000,
  },
  INSTALLMENTS_NOT_ELIGIBLE: {
    title: { es: 'Plazos no disponibles', fr: 'Échelonnement indisponible', en: 'Instalments unavailable' },
    hint: {
      es: 'Este paquete no admite el pago a plazos. Elija «Pagar ahora».',
      fr: 'Ce forfait n\'autorise pas l\'échelonnement. Choisissez « Payer maintenant ».',
      en: 'This bundle does not allow instalments. Choose "Pay now".',
    },
    cta: 'inline',
  },
  INSTALLMENT_FREQUENCY_UNSUPPORTED: {
    title: { es: 'Plazos no disponibles', fr: 'Échelonnement indisponible', en: 'Instalments unavailable' },
    hint: {
      es: 'La configuración del paquete es inválida. Contacte el soporte o pague ahora.',
      fr: 'La configuration du forfait est invalide. Contactez le support ou payez maintenant.',
      en: 'The bundle configuration is invalid. Contact support or pay now.',
    },
    cta: 'support',
  },
  INSTALLMENT_WINDOW_EXCEEDED: {
    title: { es: 'Demasiadas cuotas', fr: 'Trop d\'échéances', en: 'Too many tranches' },
    hint: {
      es: 'La última cuota superaría la fecha límite. Elija menos cuotas.',
      fr: 'La dernière échéance dépasserait la date limite. Choisissez moins d\'échéances.',
      en: 'The last tranche would pass the deadline. Choose fewer tranches.',
    },
    cta: 'inline',
  },
  INVALID_INSTALLMENTS_COUNT: {
    title: { es: 'Número de cuotas inválido', fr: 'Nombre d\'échéances invalide', en: 'Invalid number of tranches' },
    hint: {
      es: 'Elija uno de los números de cuotas propuestos.',
      fr: 'Choisissez l\'un des nombres d\'échéances proposés.',
      en: 'Choose one of the proposed numbers of tranches.',
    },
    cta: 'inline',
  },
  AMOUNT_TOO_SMALL: {
    title: { es: 'Importe demasiado bajo', fr: 'Montant trop faible', en: 'Amount too small' },
    hint: {
      es: 'Este importe no puede pagarse a plazos. Elija «Pagar ahora».',
      fr: 'Ce montant ne peut pas être échelonné. Choisissez « Payer maintenant ».',
      en: 'This amount cannot be split. Choose "Pay now".',
    },
    cta: 'inline',
  },
  INSTALLMENT_NOT_FOUND: {
    title: { es: 'Cuota no encontrada', fr: 'Échéance introuvable', en: 'Tranche not found' },
    hint: {
      es: 'Recargue la página para ver el calendario actual.',
      fr: 'Rechargez la page pour voir l\'échéancier actuel.',
      en: 'Reload the page to see the current schedule.',
    },
    cta: 'back',
  },
  INSTALLMENT_NOT_PAYABLE: {
    title: { es: 'Cuota no pagable', fr: 'Échéance non payable', en: 'Tranche not payable' },
    hint: {
      es: 'Esta cuota ya está pagada o en curso de pago.',
      fr: 'Cette échéance est déjà payée ou en cours de paiement.',
      en: 'This tranche is already paid or being paid.',
    },
    cta: 'back',
  },
  INSTALLMENT_OUT_OF_ORDER: {
    title: { es: 'Orden de las cuotas', fr: 'Ordre des échéances', en: 'Tranche order' },
    hint: {
      es: 'Las cuotas se pagan en orden: pague primero la cuota anterior.',
      fr: 'Les échéances se paient dans l\'ordre : payez d\'abord la précédente.',
      en: 'Tranches are paid in order: pay the previous one first.',
    },
    cta: 'back',
  },
  UNKNOWN_ERROR: {
    title: {
      es: 'Error inesperado',
      fr: 'Erreur inattendue',
      en: 'Unexpected error',
    },
    hint: {
      es: 'Reintente o contacte el soporte si el problema persiste.',
      fr: 'Réessayez ou contactez le support si le problème persiste.',
      en: 'Retry or contact support if the problem persists.',
    },
    cta: 'retry',
    retryCooldownMs: 3000,
  },
}

/**
 * Fallback entry used when an unknown code comes from the backend.
 * Guarantees the UI never renders an empty state.
 */
export const BUNDLE_ERROR_FALLBACK: BundleErrorCatalogEntry = BUNDLE_ERROR_CATALOG.UNKNOWN_ERROR

export function getBundleErrorEntry(code: string): BundleErrorCatalogEntry {
  return BUNDLE_ERROR_CATALOG[code] ?? BUNDLE_ERROR_FALLBACK
}
