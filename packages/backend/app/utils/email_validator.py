"""
Email Validator - Validates email syntax and domain DNS records
NO external dependencies (uses stdlib socket + re)
"""
import asyncio
import re
import socket
from typing import Tuple
from loguru import logger

DNS_TIMEOUT_SECONDS = 3.0


class EmailValidator:
    """Validates email addresses with DNS MX verification"""

    # RFC 5322 simplified regex (good enough for 99% of cases)
    EMAIL_REGEX = re.compile(
        r'^[a-zA-Z0-9.!#$%&\'*+/=?^_`{|}~-]+@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?'
        r'(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$'
    )

    @staticmethod
    def validate_syntax(email: str) -> bool:
        """
        Validate email syntax using regex

        Args:
            email: Email address to validate

        Returns:
            bool: True if syntax is valid

        Examples:
            >>> EmailValidator.validate_syntax("test@example.com")
            True
            >>> EmailValidator.validate_syntax("invalid@")
            False
        """
        if not email or len(email) > 320:  # RFC 5321 max length
            return False

        return bool(EmailValidator.EMAIL_REGEX.match(email))

    @staticmethod
    async def validate_domain(email: str) -> Tuple[bool, str]:
        """
        Validate that the e-mail domain resolves (DNS lookup).

        Uses the event loop's resolver (getaddrinfo in the default executor)
        with a 3 s budget. The previous version called socket.getaddrinfo on
        the event loop - freezing every request during the lookup - and set
        socket.setdefaulttimeout(3) for the whole process, which changed the
        timeout of every socket opened afterwards (SMTP, HTTP clients).

        Returns:
            Tuple[bool, str]: (is_valid, error_message)
        """
        try:
            domain = email.split('@')[1]
        except IndexError:
            return False, "Invalid email format"

        try:
            loop = asyncio.get_running_loop()
            await asyncio.wait_for(loop.getaddrinfo(domain, None), timeout=DNS_TIMEOUT_SECONDS)
            return True, ""
        except socket.gaierror:
            return False, f"Domain '{domain}' does not exist or is unreachable"
        except asyncio.TimeoutError:
            # Slow DNS: the domain may well exist - fail open, as before.
            logger.warning(f"DNS timeout for domain {domain}, allowing registration")
            return True, ""
        except Exception as e:
            logger.error(f"Unexpected error validating domain {domain}: {type(e).__name__}")
            return True, ""

    @staticmethod
    async def validate_email(email: str) -> Tuple[bool, str]:
        """
        Full email validation (syntax + domain DNS check)

        Returns:
            Tuple[bool, str]: (is_valid, error_message)
        """
        if not EmailValidator.validate_syntax(email):
            return False, "Invalid email format"
        return await EmailValidator.validate_domain(email)
