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
import os
import random
import ssl
from typing import Optional, Dict, Callable, Any, Union

from .connection import WebSocketConnection
from .utils import create_ssl_context_from_jks
from .discovery import get_corehub_address, CoreHubDiscovery
from .exceptions import (
    GluesyncError,
    GluesyncConnectionError,
    GluesyncAuthenticationError,
    GluesyncLicenseError,
    GluesyncSSLError
)


logger = logging.getLogger("Gluesync.client")

# Seconds between two reconnection attempts. The first attempt after a connection
# that held starts at once; the waits then double from the first to the longest.
FIRST_RETRY_DELAY = 1.0
MAX_RETRY_DELAY = 30.0
# A connection that lasted this long puts the waits back to the start. A CoreHub
# that accepts and closes again and again is not one to call without a pause.
HELD_LONG_ENOUGH = 30.0
# How long an asynchronous callback of the application can hold up the client.
# It then goes on in the background: a reconnection never depends on it.
CALLBACK_WAIT = 10.0


class GluesyncClient:
    """
    Main client for interacting with Gluesync CoreHub services.
    Manages the connection, authentication, and WebSocket communication with the CoreHub.
    """
    
    def __init__(
        self,
        host: Optional[str] = None,
        port: int = 1717,
        license_file_path: str = "gs-license.dat",
        module_tag: str = "python-module",
        use_ssl: bool = False,
        keystore_path: Optional[str] = None,
        keystore_password: Optional[str] = None,
        security_config: Optional[str] = None,
        ping_interval: float = 5.0,
        timeout: float = 10.0,
        discovery_start_port: int = 1717,
        discovery_port_range: int = 10,
        verify_ssl: bool = True
    ):
        """
        Initialize the Gluesync client.
        
        Args:
            host: Hostname or IP address of the CoreHub
            port: Port number for the CoreHub WebSocket
            license_file_path: Path to the gs-license.dat file
            module_tag: Name/tag for this module
            use_ssl: Whether to use SSL/TLS for the connection
            keystore_path: Path to the JKS keystore file (can be overridden by security_config)
            keystore_password: Password for the JKS keystore (can be overridden by security_config)
            security_config: Path to the security configuration JSON file (contains SSL and DH parameters)
            ping_interval: Interval in seconds between ping messages
            timeout: Connection timeout in seconds
            discovery_start_port: Starting port for CoreHub discovery
            discovery_port_range: Number of ports to scan during discovery
            verify_ssl: Whether to verify the SSL certificate
            
        Raises:
            GluesyncLicenseError: If the license file is invalid
            GluesyncSSLError: If SSL configuration is invalid
        """
        self.host = host
        # Track whether the host was explicitly provided. When it is (e.g. a
        # hardcoded CoreHub DNS name on platforms where UDP autodiscovery is
        # unavailable, such as Windows), reconnection must keep targeting that
        # host directly and must never clear it to fall back to discovery.
        self._host_explicitly_set = host is not None
        self.port = port
        self.module_tag = module_tag
        self.use_ssl = use_ssl
        self.ping_interval = ping_interval
        self.timeout = timeout
        self.discovery_start_port = discovery_start_port
        self.discovery_port_range = discovery_port_range
        self.security_config = security_config
        self.verify_ssl = verify_ssl
        
        # Store license file path
        self.license_file_path = license_file_path
            
        # SSL context setup
        self.ssl_context = None
        if self.use_ssl:
            try:
                # Create an SSL context that skips certificate verification if verify_ssl is False
                self.ssl_context = ssl.create_default_context()
                self.ssl_context.check_hostname = self.verify_ssl
                self.ssl_context.verify_mode = ssl.CERT_REQUIRED if self.verify_ssl else ssl.CERT_NONE
                
                # If security_config is provided, use it for SSL configuration
                if security_config:
                    import json
                    import os
                    
                    # Log the absolute path to the security config file
                    abs_security_config = os.path.abspath(security_config)
                    logger.info(f"Loading security config from: {abs_security_config}")
                    
                    if not os.path.exists(abs_security_config):
                        raise GluesyncSSLError(f"Security config file not found: {abs_security_config}")
                    
                    with open(abs_security_config, 'r') as f:
                        config = json.load(f)
                        # logger.info(f"Loaded security config: {config}")
                    
                    if 'ssl' not in config:
                        raise GluesyncSSLError(f"SSL configuration not found in security config file")
                    
                    ssl_config = config['ssl']
                    
                    # Use the SSL config from the file
                    jks_path = ssl_config.get('sslCertificatePath')
                    cert_password = ssl_config.get('certificatePassword')
                    
                    # Make sure the certificate path is absolute
                    if jks_path and not os.path.isabs(jks_path):
                        # If path is relative, resolve it relative to the config file location
                        config_dir = os.path.dirname(os.path.abspath(security_config))
                        jks_path = os.path.join(config_dir, jks_path)
                        logger.info(f"Resolved relative certificate path to: {jks_path}")
                    
                    # Log the certificate path
                    logger.info(f"Using certificate path: {jks_path}")
                    
                    if not jks_path or not cert_password:
                        raise GluesyncSSLError("SSL certificate path and password are required in security config")
                    
                    # Verify certificate file exists
                    if not os.path.exists(jks_path):
                        raise GluesyncSSLError(f"Certificate file not found at path: {jks_path}")
                        
                    try:
                        # Create SSL context with the config from the file
                        self.ssl_context = create_ssl_context_from_jks(
                            jks_path, 
                            cert_password,
                            alias=ssl_config.get('certificateAlias'),
                            key_password=ssl_config.get('certificateKeyPassword')
                        )
                        
                        # Apply the verify_ssl setting to the SSL context
                        self.ssl_context.check_hostname = self.verify_ssl
                        self.ssl_context.verify_mode = ssl.CERT_REQUIRED if self.verify_ssl else ssl.CERT_NONE
                        
                        logger.info("SSL context created successfully from security config")
                    except Exception as e:
                        logger.error(f"Failed to create SSL context from {jks_path}: {str(e)}")
                        raise GluesyncSSLError(f"Failed to create SSL context: {str(e)}")
                else:
                    # Fall back to direct parameters if security_config is not provided
                    if not keystore_path or not keystore_password:
                        raise GluesyncSSLError("Keystore path and password are required for SSL connections")
                    
                    # Verify certificate file exists
                    if not os.path.exists(keystore_path):
                        raise GluesyncSSLError(f"Certificate file not found at path: {keystore_path}")
                        
                    try:
                        self.ssl_context = create_ssl_context_from_jks(keystore_path, keystore_password)
                        
                        # Apply the verify_ssl setting to the SSL context
                        self.ssl_context.check_hostname = self.verify_ssl
                        self.ssl_context.verify_mode = ssl.CERT_REQUIRED if self.verify_ssl else ssl.CERT_NONE
                        
                        logger.info("SSL context created successfully")
                    except Exception as e:
                        logger.error(f"Failed to create SSL context from {keystore_path}: {str(e)}")
                        raise GluesyncSSLError(f"Failed to create SSL context: {str(e)}")
            except Exception as e:
                logger.error(f"Failed to create SSL context: {e}")
                raise GluesyncSSLError(f"Failed to create SSL context: {e}")
        
        # Setup WebSocket connection
        self._connection = None
        self._token = None
        self._reconnecting = False
        self._reconnect_task = None
        # True from connect() to disconnect(): a lost connection is restored.
        self._stay_connected = False
        # One handshake at a time. Created on the event loop that uses it.
        self._handshake_lock = None
        self._connected_at = None
        # Reconnection attempts since a connection last held
        self._attempts = 0
        self._callback_tasks = set()
        
        # Event handlers
        self.on_connected: Optional[Callable[[str], Any]] = None
        self.on_disconnected: Optional[Callable[[str], Any]] = None
        self.on_error: Optional[Callable[[Exception], Any]] = None
        self.on_reconnecting: Optional[Callable[[], Any]] = None
        self.on_reconnected: Optional[Callable[[str], Any]] = None
        self.on_token_updated: Optional[Callable[[str], Any]] = None
    
    @property
    def token(self) -> Optional[str]:
        """
        Get the JWT token received from CoreHub after authentication.
        
        Returns:
            The JWT token as a string, or None if not authenticated
        """
        if self._connection and self._connection.token:
            return self._connection.token
        return self._token
    
    @property
    def connection_status(self) -> str:
        """
        Get the current connection status.
        
        Returns:
            String describing the connection status
        """
        if not self._connection:
            return "Not initialized"
            
        if self._connection.is_connected:
            return "Connected"
            
        return "Disconnected"
    
    @property
    def is_connected(self) -> bool:
        """
        Check if the client is currently connected to CoreHub.
        
        Returns:
            True if connected, False otherwise
        """
        return self._connection is not None and self._connection.is_connected
    
    def get_connection_headers(self) -> Dict[str, str]:
        """
        Generate the HTTP headers for the WebSocket connection.
        
        Returns:
            Dictionary of HTTP headers
            
        Raises:
            GluesyncLicenseError: If the license file cannot be read
        """
        headers = {
            "Module-License": self._get_license_content(),
            "Module-Tag": self.module_tag
        }
        return headers
        
    def _get_license_content(self) -> str:
        """
        Load and get the license content from the file.
        
        Returns:
            The license content as a string
            
        Raises:
            GluesyncLicenseError: If the license file cannot be read
        """
        if not os.path.exists(self.license_file_path):
            raise GluesyncLicenseError(f"License file not found: {self.license_file_path}")
            
        try:
            with open(self.license_file_path, 'r') as file:
                return file.read().strip()
        except Exception as e:
            raise GluesyncLicenseError(f"Failed to read license file: {e}")
    
    async def connect(self) -> str:
        """
        Connect to the CoreHub and perform the handshake authentication.
        
        If a host was not explicitly provided in __init__, this method will
        attempt to discover the CoreHub on the local network before connecting.
        
        Returns:
            The JWT token received from the server
            
        Raises:
            GluesyncConnectionError: If the connection fails
            GluesyncAuthenticationError: If authentication fails
        """
        if self.is_connected:
            logger.warning("Already connected to CoreHub")
            return self.token
        
        stayed_connected = self._stay_connected
        self._stay_connected = True
        try:
            token = await self._open_connection()
        except BaseException:
            # A first connection is the caller's to retry. A lost one is not: its
            # reconnection goes on.
            if not stayed_connected:
                self._stay_connected = False
            raise
        if not self._stay_connected and self.is_connected:
            # disconnect() was called while the handshake was in progress
            await self._connection.disconnect()
            raise GluesyncConnectionError("Disconnected by client while connecting")
        return token
    
    async def _open_connection(self) -> str:
        """
        Open a connection and perform the handshake, unless there is one already.
        
        Returns:
            The JWT token received from the server
        """
        if self._handshake_lock is None:
            self._handshake_lock = asyncio.Lock()
        async with self._handshake_lock:
            if self.is_connected:
                return self.token
            if self._connection is not None:
                # Its end must be reported before the new connection, not after it
                await self._connection.report_if_closed()
            
            if self.host is None:
                await self._discover_host()
            
            # Read at each attempt: the license can be replaced at any time
            headers = self.get_connection_headers()
            connection = WebSocketConnection(
                host=self.host,
                port=self.port,
                headers=headers,
                ssl_context=self.ssl_context,
                ping_interval=self.ping_interval,
                timeout=self.timeout,
                verify_ssl=self.verify_ssl
            )
            connection.on_connected = self._handle_connected
            connection.on_disconnected = self._handle_disconnected
            connection.on_error = self._handle_error
            self._connection = connection
            
            self._token = await connection.connect()
            return self._token
    
    async def _discover_host(self):
        """
        Find the CoreHub on the local network and keep its address.
        """
        try:
            logger.info("No host provided, using UDP autodiscovery to find CoreHub...")
            self.host = await get_corehub_address(
                start_port=self.discovery_start_port,
                port_range=self.discovery_port_range,
                ssl_context=self.ssl_context,
                verify_ssl=self.verify_ssl
            )
            logger.info(f"CoreHub discovered at {self.host}")
        except Exception as e:
            logger.error(f"Failed to discover CoreHub: {e}")
            raise GluesyncConnectionError(f"Failed to discover CoreHub: {e}")
    
    async def disconnect(self):
        """
        Disconnect from the CoreHub and stay disconnected.
        
        No reconnection follows, and one already in progress is stopped.
        Call connect() to connect again; automatic reconnection on a lost
        connection then works as before.
        
        Raises:
            GluesyncConnectionError: If an error occurs during disconnection
        """
        self._stay_connected = False
        reconnection_stopped = await self._stop_reconnect_task()
        
        if not self.is_connected:
            if not reconnection_stopped:
                logger.warning("Not connected to CoreHub")
            return
            
        await self._connection.disconnect()
    
    async def _handle_connected(self, token: str):
        """
        Handle the connected event.
        
        Args:
            token: The JWT token received from the server
        """
        logger.info("Connected to CoreHub successfully")
        self._token = token
        self._connected_at = asyncio.get_running_loop().time()
        
        if self.on_connected:
            await self._call_callback(self.on_connected, token)
            
        # Notify token update listeners when initially connected
        if self.on_token_updated:
            await self._call_callback(self.on_token_updated, token)
    
    async def _handle_disconnected(self, reason: str):
        """
        Handle the disconnected event.
        
        Args:
            reason: The reason for disconnection
        """
        logger.info(f"Disconnected from CoreHub: {reason}")
        self._connection_ended(asyncio.get_running_loop().time() - self._connected_at)
        
        if self.on_disconnected:
            await self._call_callback(self.on_disconnected, reason)
        
        # Checked after the callback, which may call disconnect() itself
        if self._stay_connected:
            self._start_reconnect_task()
    
    async def _handle_error(self, error: Exception):
        """
        Handle the error event.
        
        Args:
            error: The exception that occurred
        """
        logger.error(f"Error in connection: {error}")
        
        if self.on_error:
            await self._call_callback(self.on_error, error)
    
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
        except (Exception, asyncio.CancelledError) as e:
            logger.error(f"Error in callback: {e!r}")
            return
        if not asyncio.iscoroutine(result):
            return
        
        # In a task of its own: nothing it does, or fails to do, ends the caller.
        # A callback can also call disconnect(), which stops the reconnection
        # that waits here.
        task = asyncio.ensure_future(result)
        self._callback_tasks.add(task)
        task.add_done_callback(self._callback_done)
        await asyncio.wait({task}, timeout=CALLBACK_WAIT)
        if not task.done():
            logger.warning(
                f"A callback has not returned after {CALLBACK_WAIT:g} seconds: going on without it"
            )
    
    def _callback_done(self, task: asyncio.Task):
        """
        Log how a callback of the application failed, if it did.
        """
        self._callback_tasks.discard(task)
        if task.cancelled():
            logger.error("Error in callback: cancelled")
        elif task.exception() is not None:
            logger.error(f"Error in callback: {task.exception()!r}")
    
    def _connection_ended(self, held_for: float):
        """
        Put the waits between attempts back to the start after a connection that held.
        """
        if held_for >= HELD_LONG_ENOUGH:
            self._attempts = 0
    
    def _next_delay(self) -> float:
        """
        Get the wait before the next attempt, in seconds, and count the attempt.
        
        Up to half of it is random, so that the modules of a CoreHub that comes
        back do not all call it at the same moment.
        """
        attempts = self._attempts
        self._attempts += 1
        if attempts == 0:
            return 0.0
        longest = min(FIRST_RETRY_DELAY * 2 ** min(attempts - 1, 30), MAX_RETRY_DELAY)
        return longest * random.uniform(0.5, 1.0)
            
    def _start_reconnect_task(self):
        """
        Start the reconnection task if not already running.
        
        A running one needs no telling: it ends only on a live connection.
        """
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.ensure_future(self._reconnect())
            
    async def _stop_reconnect_task(self) -> bool:
        """
        Stop the reconnection task and wait until it has ended.
        
        Returns:
            True if a reconnection was in progress, False otherwise
        """
        task = self._reconnect_task
        if task is None or task.done():
            return False
        task.cancel()
        await asyncio.wait({task})
        logger.info("Reconnection stopped by client")
        return True
            
    async def _reconnect(self):
        """
        Try to connect until there is a live connection or disconnect() is called.

        There is no last attempt: whatever makes one fail (no network, no DNS
        name, TLS, a timeout, a refused or unreadable license) leads to the next.
        The condition is checked again after the callbacks, during which the new
        connection can be lost too.

        disconnect() ends it. The _stay_connected checks are needed besides the
        cancellation: asyncio.wait_for can swallow one before Python 3.12.
        """
        self._reconnecting = True
        try:
            logger.info("Starting reconnection process...")
            if self.on_reconnecting:
                await self._call_callback(self.on_reconnecting)
            
            while self._stay_connected and not self.is_connected:
                delay = self._next_delay()
                if delay:
                    logger.info(f"Waiting {delay:.1f} seconds before the next reconnection attempt...")
                    await asyncio.sleep(delay)
                try:
                    await self._attempt_reconnect()
                except Exception as e:
                    logger.warning(f"Reconnection attempt failed: {e}")
        finally:
            self._reconnecting = False
            
    async def _attempt_reconnect(self):
        """
        Attempt once to reconnect: to the known host, then to a discovered one.
        """
        try:
            token = await self._open_connection()
        except Exception as e:
            # A host that was provided explicitly (e.g. a DNS name on a platform
            # without UDP discovery such as Windows) is never given up.
            if self._host_explicitly_set or not self._stay_connected:
                raise
            logger.warning(f"Direct reconnection to {self.host} failed: {e}")
            token = await self._reconnect_to_discovered_host()
        
        if not self._stay_connected:
            # Stopped during the handshake
            if self.is_connected:
                await self._connection.disconnect()
            return
        
        logger.info(f"Successfully reconnected to CoreHub at {self.host}:{self.port}")
        if self.on_reconnected:
            await self._call_callback(self.on_reconnected, token)
        if self.on_token_updated:
            await self._call_callback(self.on_token_updated, token)
    
    async def _reconnect_to_discovered_host(self) -> str:
        """
        The CoreHub may have changed address: look for it, then connect.
        """
        known_host = self.host
        logger.info("Using UDP autodiscovery to find CoreHub...")
        discovery = CoreHubDiscovery(
            start_port=self.discovery_start_port,
            port_range=self.discovery_port_range,
        )
        found_host = await discovery.discover_corehub(
            ssl_context=self.ssl_context,
            verify_ssl=self.verify_ssl,
        )
        if not self._stay_connected:
            raise GluesyncConnectionError("Disconnected by client")
        if found_host != known_host:
            logger.info(f"CoreHub address changed from {known_host} to {found_host}")
        self.host = found_host
        return await self._open_connection()
