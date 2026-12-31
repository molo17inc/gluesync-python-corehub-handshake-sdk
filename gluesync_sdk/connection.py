#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
This file is part of Gluesync.

Gluesync SDK is dual-licensed under the following licenses:

1. GNU General Public License (GPL) Version 3
   You may use, modify, and distribute this software under the terms of the GPL v3.
   See the LICENSE-GPL file or <http://www.gnu.org/licenses/gpl-3.0.html> for details.
   This option is available at no cost, but any derivative works must also be licensed under GPL v3.

2. MOLO17 Commercial License
   Alternatively, you may use this software under the MOLO17 Commercial License,
   which includes a warranty and permits proprietary use. Contact MOLO17 at info@molo17.com
   for licensing terms and conditions.

You must choose one of these licenses to use this software. Using this software implies
acceptance of one of these licenses. See the accompanying LICENSE files or contact
MOLO17 for more information.

Copyright (C) 2025 MOLO17. All rights reserved.
"""

import asyncio
import logging
import ssl
from typing import Optional, Callable, Dict, Any, Union
import websockets

# Handle different versions of websockets library
try:
    # For newer versions
    from websockets.exceptions import ConnectionClosedOK, ConnectionClosedError
    
    # Create a compatible ConnectionClosed class
    class ConnectionClosed(Exception):
        def __init__(self, reason=""):
            self.reason = reason
            super().__init__(reason)
            
    # Map the new exceptions to our compatible class
    websockets_connection_closed_exceptions = (ConnectionClosedOK, ConnectionClosedError)
except ImportError:
    # For older versions
    from websockets.exceptions import ConnectionClosed
    websockets_connection_closed_exceptions = (ConnectionClosed,)

from .exceptions import (
    GluesyncConnectionError,
    GluesyncAuthenticationError,
    GluesyncTimeoutError,
    GluesyncHandshakeError,
    GluesyncClosedError
)
from .utils import get_error_from_close_reason


logger = logging.getLogger("Gluesync.connection")

# At DEBUG the websockets library logs the handshake headers and the content of
# every frame, which here means the license and the token. Its own level keeps
# this logger above DEBUG even when the application enables DEBUG elsewhere.
websockets_logger = logging.getLogger("websockets.client.gluesync")
websockets_logger.setLevel(logging.INFO)


class WebSocketConnection:
    """
    Manages WebSocket connection to Gluesync CoreHub.
    """
    
    def __init__(
        self,
        host: str,
        port: int,
        headers: Dict[str, str],
        ssl_context: Optional[ssl.SSLContext] = None,
        ping_interval: float = 1.0,
        timeout: float = 10.0,
        verify_ssl: bool = True,
        pong_timeout: Optional[float] = None
    ):
        """
        Initialize the WebSocket connection.
        
        Args:
            host: Hostname or IP address of the CoreHub
            port: Port number
            headers: HTTP headers to send with the WebSocket handshake
            ssl_context: SSL context for secure connections (optional)
            ping_interval: Interval in seconds between ping messages
            timeout: Connection timeout in seconds
            verify_ssl: Whether to verify SSL certificates (default: True)
            pong_timeout: Maximum time in seconds to wait for a pong (or any
                message) from the CoreHub before considering the connection dead.
                Defaults to max(ping_interval * 3, 15.0). This liveness watchdog
                is what detects half-open TCP connections (e.g. on Windows when
                the peer disappears without sending a TCP FIN/RST).
        """
        self.host = host
        self.port = port
        self.headers = headers
        self.ssl_context = ssl_context
        self.ping_interval = ping_interval
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.pong_timeout = (
            pong_timeout if pong_timeout is not None
            else max(ping_interval * 3, 15.0)
        )
        
        # If SSL context is provided but verify_ssl is False, modify the context
        if self.ssl_context and not self.verify_ssl:
            self.ssl_context.check_hostname = False
            self.ssl_context.verify_mode = ssl.CERT_NONE
        
        self.ws = None
        self.token = None
        self._ping_task = None
        self._receive_task = None
        self._connected = False
        # Monotonic timestamp of the last message received from the CoreHub.
        # Used by the ping loop's liveness watchdog.
        self._last_pong_time = None
        
        # Event handlers
        self.on_connected: Optional[Callable[[str], Any]] = None
        self.on_disconnected: Optional[Callable[[str], Any]] = None
        self.on_error: Optional[Callable[[Exception], Any]] = None
    
    @property
    def is_connected(self) -> bool:
        """
        Check if the connection is established.
        
        Returns:
            True if connected, False otherwise
        """
        # Different versions of the websockets library expose the connection
        # state differently. We must detect a dead socket accurately, otherwise
        # the ping/receive loops never terminate and connection-state checks
        # (used by reconnection bookkeeping) wrongly report "connected" forever.
        if not (self._connected and self.ws is not None):
            return False

        # websockets >= 14 (the new asyncio API used by 15.x, which this SDK
        # pins) and the legacy protocol both expose a `.state` enum whose OPEN
        # member indicates an open connection.
        state = getattr(self.ws, "state", None)
        if state is not None:
            state_name = getattr(state, "name", None)
            if state_name is not None:
                return state_name == "OPEN"

        # Legacy websockets (< 11) exposed a boolean `.closed` attribute.
        closed = getattr(self.ws, "closed", None)
        if isinstance(closed, bool):
            return not closed

        # As a last resort, fall back to our internally tracked flag.
        return self._connected
    
    @property
    def connection_url(self) -> str:
        """
        Get the WebSocket connection URL.
        
        Returns:
            The WebSocket URL as a string
        """
        protocol = "wss" if self.ssl_context else "ws"
        return f"{protocol}://{self.host}:{self.port}/ext-module"
    
    async def connect(self) -> str:
        """
        Establish a WebSocket connection to the CoreHub.
        
        Returns:
            The authentication token received from the server
            
        Raises:
            GluesyncConnectionError: If the connection fails
            GluesyncAuthenticationError: If authentication fails
            GluesyncTimeoutError: If the connection times out
        """
        try:
            return await self._connect()
        finally:
            # Refused, timed out or cancelled: do not leave the socket open.
            if not self._connected:
                self._drop_socket()
    
    async def _connect(self) -> str:
        """
        Open the WebSocket, perform the handshake and start the loops.
        """
        try:
            # Connect to the WebSocket server
            try:
                # Try with additional_headers (websockets >= 11.0)
                # ping_interval=None disables the library's protocol-level Ping
                # keepalive: the CoreHub handshake uses application-level text
                # "ping"/"pong" messages, and our own ping loop + pong watchdog
                # (see _ping_loop) is the single, deterministic liveness source.
                self.ws = await asyncio.wait_for(
                    websockets.connect(
                        self.connection_url,
                        additional_headers=self.headers,
                        ssl=self.ssl_context,
                        ping_interval=None,
                        logger=websockets_logger
                    ),
                    timeout=self.timeout
                )
            except TypeError:
                try:
                    # Try with extra_headers (websockets >= 10.0, < 11.0)
                    self.ws = await asyncio.wait_for(
                        websockets.connect(
                            self.connection_url,
                            extra_headers=self.headers,
                            ssl=self.ssl_context,
                            ping_interval=None,
                            logger=websockets_logger
                        ),
                        timeout=self.timeout
                    )
                except TypeError:
                    # Fallback for older versions (no headers support)
                    logger.warning("Websockets version does not support headers, connecting without them")
                    self.ws = await asyncio.wait_for(
                        websockets.connect(
                            self.connection_url,
                            ssl=self.ssl_context,
                            ping_interval=None,
                            logger=websockets_logger
                        ),
                        timeout=self.timeout
                    )
            logger.info(f"WebSocket connected to {self.connection_url}")
            logger.info(f"  - Protocol: {'WSS' if self.ssl_context else 'WS'}")
            logger.info(f"  - Host: {self.host}")
            logger.info(f"  - Port: {self.port}")
            logger.info(f"  - SSL enabled: {self.ssl_context is not None}")
            
            # Start the handshake by sending "hello"
            await self.ws.send("hello")
            logger.debug("Sent 'hello' message to CoreHub")
            
            # Wait for the token response
            logger.debug("Waiting for token response from CoreHub...")
            response = await self._receive_token()
            logger.debug(f"Received response from CoreHub (length: {len(response) if response else 0} chars)")
            
            # Check if the response is "pong" (should not happen at this stage)
            if response == "pong":
                raise GluesyncHandshakeError("Unexpected 'pong' message during handshake")
            if not isinstance(response, str) or not response.strip():
                raise GluesyncHandshakeError("The CoreHub answered the handshake without a token")
                
            # Store the token
            self.token = response
            self._connected = True
            # Seed the liveness watchdog: a successful handshake counts as a
            # fresh sign of life from the CoreHub.
            self._last_pong_time = asyncio.get_event_loop().time()
            logger.info("Authentication successful, received token")
            
            # Start the ping and receive tasks
            self._start_ping_task()
            self._start_receive_task()
            
            # Call the connected callback if set
            if self.on_connected:
                await self._call_callback(self.on_connected, self.token)
            
            return self.token
            
        except asyncio.TimeoutError:
            logger.error(f"Connection to {self.connection_url} timed out")
            raise GluesyncTimeoutError(f"Connection to {self.host}:{self.port} timed out")
            
        except ConnectionClosed as e:
            error_message = get_error_from_close_reason(str(e.reason))
            logger.error(f"Connection closed during handshake: {error_message}")
            raise GluesyncAuthenticationError(error_message)
            
        except ssl.SSLError as e:
            logger.error(f"SSL error connecting to {self.connection_url}: {e}")
            logger.error(f"SSL verify mode: {self.ssl_context.verify_mode if self.ssl_context else 'N/A'}")
            logger.error(f"SSL check hostname: {self.ssl_context.check_hostname if self.ssl_context else 'N/A'}")
            if "certificate verify failed" in str(e):
                logger.error("Certificate verification failed. You may need to set SSL_SKIP_VERIFY=true for self-signed certificates")
            if self.on_error:
                await self._call_callback(self.on_error, e)
            raise GluesyncConnectionError(f"SSL error: {e}")
            
        except Exception as e:
            logger.error(f"Failed to connect to {self.connection_url}: {e}")
            logger.error(f"Exception type: {type(e).__name__}")
            if self.on_error:
                await self._call_callback(self.on_error, e)
            raise GluesyncConnectionError(f"Failed to connect: {e}")
    
    async def disconnect(self):
        """
        Disconnect from the CoreHub.
        
        Raises:
            GluesyncConnectionError: If an error occurs during disconnection
        """
        if not self.is_connected:
            return
            
        try:
            # Cancel the ping and receive tasks
            if self._ping_task and not self._ping_task.done():
                self._ping_task.cancel()
                
            if self._receive_task and not self._receive_task.done():
                self._receive_task.cancel()
            
            # Close the WebSocket connection. Not connected from here on, so that
            # a loop still ending does not report the closed socket as lost.
            self._connected = False
            await self.ws.close()
            self.token = None
            
            logger.info("Disconnected from CoreHub")
            
            # Call the disconnected callback if set
            if self.on_disconnected:
                await self._call_callback(self.on_disconnected, "Disconnected by client")
                
        except Exception as e:
            logger.error(f"Error during disconnection: {e}")
            if self.on_error:
                await self._call_callback(self.on_error, e)
            raise GluesyncConnectionError(f"Error during disconnection: {e}")
    
    async def _receive_token(self):
        """
        Wait for the answer to "hello".

        A CoreHub that refuses the license sends a close frame and can leave the
        TCP connection open: ``recv`` then does not raise, so the state of the
        socket is looked at while waiting (see _report_closed_socket).
        """
        receiving = asyncio.ensure_future(self.ws.recv())
        deadline = asyncio.get_running_loop().time() + self.timeout
        try:
            while not receiving.done():
                refusal = self._close_reason()
                if refusal is not None:
                    raise GluesyncConnectionError(refusal)
                if asyncio.get_running_loop().time() >= deadline:
                    raise asyncio.TimeoutError()
                await asyncio.wait({receiving}, timeout=min(0.1, self.timeout))
            return receiving.result()
        finally:
            if not receiving.done():
                receiving.cancel()
    
    def _start_ping_task(self):
        """
        Start the ping task to keep the connection alive.
        """
        if self._ping_task is None or self._ping_task.done():
            self._ping_task = asyncio.create_task(self._ping_loop())
    
    def _start_receive_task(self):
        """
        Start the receive task to handle incoming messages.
        """
        if self._receive_task is None or self._receive_task.done():
            self._receive_task = asyncio.create_task(self._receive_loop())
    
    async def _ping_loop(self):
        """
        Send ping messages at regular intervals to keep the connection alive,
        and run a liveness watchdog over the responses.

        The watchdog is what makes half-open connections detectable: on a dead
        peer that never sent a TCP FIN/RST (common on Windows when the CoreHub
        host disappears), ``send`` can succeed into the kernel buffer without
        raising for a long time and ``recv`` simply blocks forever. By requiring
        a ``pong`` (or any message) within ``pong_timeout`` we deterministically
        declare the connection dead and trigger reconnection.
        """
        try:
            # A fresh handshake already seeded _last_pong_time; guard anyway.
            if self._last_pong_time is None:
                self._last_pong_time = asyncio.get_event_loop().time()

            while self.is_connected:
                await asyncio.sleep(self.ping_interval)
                if not self.is_connected:
                    break

                # Liveness watchdog: have we heard from the CoreHub recently?
                elapsed = asyncio.get_event_loop().time() - self._last_pong_time
                if elapsed > self.pong_timeout:
                    raise GluesyncConnectionError(
                        f"No pong received from CoreHub within {self.pong_timeout:.0f}s "
                        f"(last activity {elapsed:.0f}s ago); connection considered dead"
                    )

                # Bound the send so a half-open socket cannot block forever.
                await asyncio.wait_for(self.ws.send("ping"), timeout=self.timeout)
                logger.debug("Sent 'ping' to CoreHub")

            await self._report_closed_socket()
        except asyncio.CancelledError:
            logger.debug("Ping task cancelled")
        except Exception as e:
            await self._report_lost(f"Ping error: {e}", e)
    
    async def _receive_loop(self):
        """
        Handle incoming messages from the CoreHub.
        """
        try:
            while self.is_connected:
                message = await self.ws.recv()
                logger.debug(f"Received message from CoreHub (length: {len(message)})")

                # Any inbound message proves the peer is alive: feed the
                # liveness watchdog in _ping_loop.
                self._last_pong_time = asyncio.get_event_loop().time()

                # Handle pong messages
                if message == "pong":
                    logger.debug("Received 'pong' from CoreHub")
                else:
                    logger.warning(f"Received unexpected message (length: {len(message)})")

            await self._report_closed_socket()
        except asyncio.CancelledError:
            logger.debug("Receive task cancelled")
        except websockets_connection_closed_exceptions as e:
            # Different versions of the library expose the reason differently
            try:
                error_message = get_error_from_close_reason(str(e.reason))
            except AttributeError:
                error_message = str(e)
            await self._report_lost(error_message or "Closed by the CoreHub")
        except Exception as e:
            await self._report_lost(f"Connection error: {e}", e)
    
    async def _report_closed_socket(self):
        """
        Report a connection that a loop found closed without an exception.

        On a close frame the websockets library leaves the OPEN state at once,
        while ``recv`` raises only when the TCP connection ends too. The CoreHub
        can leave TCP open after its close frame (it does when a module's license
        ends), and ``recv`` then waits for good: the ping loop is the one to
        notice. The receive loop gets here when a message and the close frame
        arrive together.
        """
        await self._report_lost(self._close_reason() or "Closed by the CoreHub")
    
    def _close_reason(self) -> Optional[str]:
        """
        Get the reason of the CoreHub's close frame, None when it sent none.
        """
        close_frame = getattr(getattr(self.ws, "protocol", None), "close_rcvd", None)
        if close_frame is None:
            return None
        return get_error_from_close_reason(close_frame.reason or "") or "Closed by the CoreHub"
    
    async def report_if_closed(self):
        """
        Report the end of this connection now if no loop has done it yet.
        """
        if not self.is_connected:
            await self._report_closed_socket()
    
    async def _report_lost(self, reason: str, error: Optional[Exception] = None):
        """
        The one way a connection that the client did not close ends: log it, drop
        the socket and call the callbacks, once.

        Does nothing when the end of the connection is already reported, or when
        the client asked for it.
        """
        if not self._connected:
            return
        self._connected = False
        logger.error(f"Connection closed: {reason}")
        
        self._drop_socket()
        for task in (self._ping_task, self._receive_task):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        
        if error is not None and self.on_error:
            await self._call_callback(self.on_error, error)
        if self.on_disconnected:
            await self._call_callback(self.on_disconnected, reason)
    
    def _drop_socket(self):
        """
        End the TCP connection at once.

        A closing handshake would only delay the reconnection: the CoreHub has
        closed the connection, does not answer, or never accepted it.
        """
        transport = getattr(self.ws, "transport", None)
        if transport is not None:
            transport.abort()
    
    async def _call_callback(self, callback: Callable, *args, **kwargs):
        """
        Call a callback function safely, handling any exceptions.
        
        Args:
            callback: The callback function to call
            *args: Positional arguments to pass to the callback
            **kwargs: Keyword arguments to pass to the callback
        """
        try:
            result = callback(*args, **kwargs)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            logger.error(f"Error in callback: {e}")
