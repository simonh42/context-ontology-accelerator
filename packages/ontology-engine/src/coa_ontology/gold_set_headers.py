# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Headers the API proxy adds on the gold-set confirm route only (see ``api_proxy_handler``)."""

CALLER_TOKEN_HEADER = "X-Coa-Caller-Token"
CALLER_EMAIL_HEADER = "X-Coa-Caller-Email"
API_URL_HEADER = "X-Coa-Api-Url"
CONFIRM_RESOURCE = "/namespaces/{namespaceId}/proposals/{proposalId}/gold-set/jobs/{jobId}/confirm"
